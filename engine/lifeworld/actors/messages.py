"""User-authored messages and native input acceptance, owned by the Actor store."""

from copy import deepcopy
from typing import Any

from .authority import validate_actor_identifier


class UserMessageError(ValueError):
    def __init__(self, message: str, *, status: int = 400):
        super().__init__(message)
        self.status = status
        self.code = (
            "native_user_message_invalid"
            if status == 400
            else "native_user_message_conflict"
            if status == 409
            else "native_user_message_missing"
        )


def native_receipt(value: Any) -> dict[str, str]:
    if type(value) is not dict or set(value) != {
        "session_id",
        "native_message_id",
        "status",
    }:
        raise UserMessageError(
            "native acceptance requires session, message identity and status"
        )
    for field in ("session_id", "native_message_id"):
        if not isinstance(value[field], str) or len(value[field]) > 256:
            raise UserMessageError("invalid native acceptance identity")
        try:
            validate_actor_identifier(value[field], field)
        except ValueError as error:
            raise UserMessageError("invalid native acceptance identity") from error
    if value["status"] != "native_accepted":
        raise UserMessageError("receipt must confirm native input acceptance")
    return deepcopy(value)


def validate_outbox(value, *, sequence, interactions, principal_ids):
    if type(value) is not list or sequence != len(value):
        raise ValueError("Actor message sequence does not match its outbox")
    by_interaction = {row["interaction_id"]: row for row in interactions}
    accepted_ids = set()
    for index, row in enumerate(value):
        fields = {
            "sequence",
            "message_id",
            "interaction_id",
            "decision_id",
            "actor_id",
            "text",
            "subject",
            "authored_world_sec",
            "committed_world_sec",
            "status",
            "native_receipt",
            "accepted_world_sec",
            "question_id",
            "deliver_after_sec",
        }
        if type(row) is not dict or set(row) != fields:
            raise ValueError(
                "Actor outbox must use the current native acceptance contract"
            )
        row = deepcopy(row)
        if (
            type(row["sequence"]) is not int
            or row["sequence"] != index + 1
            or row["message_id"] != f"actor-message-{index}"
        ):
            raise ValueError("Actor message identity/sequence is inconsistent")
        interaction = by_interaction.get(row["interaction_id"])
        if (
            interaction is None
            or row["actor_id"] not in principal_ids
            or row["actor_id"] != interaction["actor_id"]
            or row["decision_id"] != interaction["decision_id"]
            or row["text"] != interaction["human_message"]["body"]
            or row["subject"] != interaction["human_message"]["subject"]
            or not row["text"]
            or interaction["trigger"]["type"] == "UserMessageDelivered"
            and row["question_id"] is None
        ):
            raise ValueError(
                "Actor message is not backed by its actual proactive speech act"
            )
        if row["question_id"] is not None and (
            not isinstance(row["question_id"], str) or not row["question_id"]
        ):
            raise ValueError("Actor message question identity is invalid")
        for key in ("authored_world_sec", "committed_world_sec"):
            if type(row[key]) is not int or row[key] < 0:
                raise ValueError("invalid Actor message time")
        if (
            type(row["deliver_after_sec"]) is not int
            or row["deliver_after_sec"] < row["authored_world_sec"]
        ):
            raise ValueError("invalid Actor message delivery time")
        if row["committed_world_sec"] < row["authored_world_sec"]:
            raise ValueError("Actor message committed before its source event")
        if row["status"] in {"pending", "expired", "tool_delivered"}:
            if (
                row["native_receipt"] is not None
                or row["accepted_world_sec"] is not None
            ):
                raise ValueError("pending message cannot claim native acceptance")
            if row["status"] in {"expired", "tool_delivered"} and row["question_id"] is None:
                raise ValueError("expired outbox message requires a question")
        elif row["status"] == "native_accepted":
            receipt = native_receipt(row["native_receipt"])
            identity = (receipt["session_id"], receipt["native_message_id"])
            if identity in accepted_ids:
                raise ValueError(
                    "a native input was reused for different Actor messages"
                )
            accepted_ids.add(identity)
            if type(row["accepted_world_sec"]) is not int or row[
                "accepted_world_sec"
            ] < max(row["committed_world_sec"], row["deliver_after_sec"]):
                raise ValueError("invalid native acceptance time")
        else:
            raise ValueError("unknown Actor message delivery state")
    return deepcopy(value)
