"""Bounded reconsideration of an atomically rejected Actor business decision."""

from copy import deepcopy

MAX_COMMIT_ATTEMPTS = 3


def recoverable(code):
    # Authority and active-constraint failures are not business negotiation.
    return not any(
        word in code.lower()
        for word in (
            "forbidden",
            "denied",
            "permission",
            "authority",
            "constraint",
            "staff_required",
            "manager_required",
            "owner_required",
            "prohibited",
        )
    )


def rejection(outcome, decision_id, code, message):
    return {
        "decision_id": decision_id,
        "error_code": code,
        "message": message,
        "world_mutated": False,
        "selected_outcome": outcome.decision.selected_outcome,
        "domain_intents": [
            {
                "capability": intent.capability,
                "instance_id": intent.instance_id,
                "payload": deepcopy(intent.payload),
            }
            for intent in outcome.decision.domain_intents
        ],
        "model_audit": deepcopy(outcome.decision.audit),
    }


def validate(value, queues):
    if not isinstance(value, dict):
        raise ValueError("Actor corrections must be an object")
    result = {}
    for identity, rows in value.items():
        key = tuple(identity.split("|"))
        if key not in queues or not queues[key]:
            raise ValueError("Actor correction has no pending trigger")
        if not isinstance(rows, list) or not 0 < len(rows) < MAX_COMMIT_ATTEMPTS:
            raise ValueError("Actor correction exceeds its attempt budget")
        for row in rows:
            if (
                not isinstance(row, dict)
                or set(row)
                != {
                    "decision_id",
                    "error_code",
                    "message",
                    "world_mutated",
                    "selected_outcome",
                    "domain_intents",
                    "model_audit",
                }
                or row["world_mutated"] is not False
                or any(
                    not isinstance(row[k], str) or not row[k]
                    for k in (
                        "decision_id",
                        "error_code",
                        "message",
                        "selected_outcome",
                    )
                )
                or not recoverable(row["error_code"])
                or not isinstance(row["domain_intents"], list)
                or not isinstance(row["model_audit"], dict)
            ):
                raise ValueError("Actor correction receipt is malformed")
        result[key] = deepcopy(rows)
    return result
