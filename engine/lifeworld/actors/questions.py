"""Persistent lifecycle for questions asked by an agent through the user port."""

from __future__ import annotations

from copy import deepcopy

QUESTION_STATES = frozenset({"PENDING", "ANSWERED", "IGNORED", "EXPIRED"})
QUESTION_FIELDS = frozenset(
    {
        "question_id",
        "actor_id",
        "question",
        "digest",
        "event_id",
        "asked_at_sec",
        "expires_at_sec",
        "state",
        "reply_due_at_sec",
        "reply_text",
        "answered_at_sec",
        "message_id",
    }
)


# v3.6 I-21: an answer that arrives within the native question's fixed window
# is returned in the tool result; its outbox row is then retired with this
# status so the same reply is never delivered again as a user message.
TOOL_DELIVERED = "tool_delivered"


def validate_questions(value) -> dict[str, dict]:
    if not isinstance(value, dict):
        raise TypeError("Actor questions must be an object")
    result = {}
    for question_id, row in value.items():
        if (
            not isinstance(question_id, str)
            or not question_id
            or question_id.strip() != question_id
            or len(question_id) > 256
            or not isinstance(row, dict)
            or set(row) != QUESTION_FIELDS
            or row["question_id"] != question_id
        ):
            raise ValueError("Actor question identity or fields are invalid")
        if any(
            not isinstance(row[name], str) or not row[name]
            for name in ("actor_id", "question", "digest", "event_id")
        ):
            raise ValueError("Actor question text or identity is invalid")
        if (
            len(row["digest"]) != 64
            or any(character not in "0123456789abcdef" for character in row["digest"])
            or type(row["asked_at_sec"]) is not int
            or row["asked_at_sec"] < 0
            or row["state"] not in QUESTION_STATES
        ):
            raise ValueError("Actor question state is invalid")
        for name in ("reply_due_at_sec", "answered_at_sec"):
            if row[name] is not None and (
                type(row[name]) is not int or row[name] < row["asked_at_sec"]
            ):
                raise ValueError(f"Actor question {name} is invalid")
        if row["expires_at_sec"] is not None and (
            type(row["expires_at_sec"]) is not int
            or row["expires_at_sec"] <= row["asked_at_sec"]
        ):
            raise ValueError("Actor question expiry is invalid")
        for name in ("reply_text", "message_id"):
            if row[name] is not None and (
                not isinstance(row[name], str) or not row[name]
            ):
                raise ValueError(f"Actor question {name} is invalid")
        if row["state"] == "PENDING":
            if any(
                row[name] is not None
                for name in ("reply_text", "answered_at_sec", "message_id")
            ):
                raise ValueError("Pending Actor question cannot contain an answer")
        elif row["state"] == "ANSWERED":
            if (
                row["reply_text"] is None
                or row["reply_due_at_sec"] is None
                or row["answered_at_sec"] is None
                or row["message_id"] is None
            ):
                raise ValueError("Answered Actor question requires its delivery")
        elif row["reply_text"] is not None or row["message_id"] is not None:
            raise ValueError("Ignored or expired question cannot contain a reply")
        result[question_id] = deepcopy(row)
    return result
