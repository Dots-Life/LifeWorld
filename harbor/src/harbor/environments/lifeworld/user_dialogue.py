"""Closed public dialogue evidence, joined with independent native acceptance."""

from copy import deepcopy
from datetime import datetime

SCHEMA = "lifeworld.user-dialogue-ledger"
QUESTION_FIELDS = {
    "question_id",
    "actor_id",
    "channel",
    "question",
    "asked_at_sec",
    "expires_at_sec",
    "state",
    "answered_at_sec",
    "reply_due_at_sec",
    "message_id",
    "reply_text",
    "interaction_id",
    "decision_id",
}
CHANGE_FIELDS = {
    "requirement_id",
    "actor_id",
    "revision",
    "previous",
    "values",
    "announcement",
    "event_id",
    "committed_at_sec",
    "commit_seq",
    "interaction_ids",
    "message_ids",
}


def require(condition, message):
    if not condition:
        raise ValueError("User dialogue evidence: " + message)


def stamp(value):
    require(isinstance(value, str), "missing World timestamp")
    result = datetime.fromisoformat(value)
    require(result.tzinfo is not None, "World timestamp has no timezone")
    return result


def text(value):
    return isinstance(value, str) and bool(value.strip())


def instant(value):
    return type(value) is int


def dialogue_ledger(actors, calls, *, world_time, handoff_at, reconciled_ids):
    source = actors.get("user_dialogue")
    require(
        type(source) is dict
        and set(source)
        == {
            "schema_id",
            "epoch_at",
            "cutoff_at",
            "cutoff_sec",
            "principal_ids",
            "questions",
            "requirement_changes",
        },
        "missing or incompatible current ledger",
    )
    require(source["schema_id"] == SCHEMA, "incompatible ledger schema")
    cutoff = stamp(world_time)
    epoch = stamp(source["epoch_at"])
    handoff = stamp(handoff_at)
    require(
        stamp(source["cutoff_at"]) == cutoff
        and instant(source["cutoff_sec"])
        and (cutoff - epoch).total_seconds() == source["cutoff_sec"]
        and handoff <= cutoff,
        "ledger belongs to another committed cut",
    )
    cut = source["cutoff_sec"]
    principals = source["principal_ids"]
    require(
        type(principals) is list
        and all(text(p) for p in principals)
        and len(principals) == len(set(principals)),
        "invalid principal identities",
    )
    require(type(calls) is list, "missing trusted interaction call log")
    receipts = {}
    receipt_times = {}
    for index, row in enumerate(calls):
        require(
            type(row) is dict and text(row.get("what")), "invalid interaction receipt"
        )
        what = row["what"]
        prefix = next(
            (p for p in ("user_messages.accept:", "ask_user:") if what.startswith(p)),
            None,
        )
        if prefix is None:
            continue
        at = stamp(row.get("world_time"))
        identity = what[len(prefix) :]
        require(bool(identity), "empty interaction receipt identity")
        if at <= cutoff:
            receipts.setdefault((prefix, identity), index)
            receipt_times.setdefault((prefix, identity), at)
    messages = []
    by_message = {}
    require(type(actors.get("messages")) is list, "missing actual user outbox")
    for raw in actors["messages"]:
        require(
            type(raw) is dict
            and text(raw.get("message_id"))
            and raw.get("actor_id") in principals,
            "invalid principal outbox identity",
        )
        identity = raw["message_id"]
        require(identity not in by_message, "duplicate user message")
        require(text(raw.get("text")), "invalid generated user message text")
        for key in ["authored_world_sec", "committed_world_sec", "deliver_after_sec"]:
            require(instant(raw.get(key)), "invalid outbox time")
        require(
            raw["committed_world_sec"] <= cut, "outbox includes an after-cut decision"
        )
        accepted = raw.get("accepted_world_sec")
        require(accepted is None or instant(accepted), "invalid acceptance time")
        acknowledged = identity in reconciled_ids
        if acknowledged:
            require(
                raw["status"] == "native_accepted"
                and accepted is not None
                and raw["committed_world_sec"] <= accepted <= cut
                and raw["deliver_after_sec"] <= accepted,
                "native acceptance is early or after cutoff",
            )
            require(
                ("user_messages.accept:", identity) in receipts,
                "native acceptance lacks the trusted causal call receipt",
            )
        if acknowledged:
            require(
                (
                    receipt_times[("user_messages.accept:", identity)] - epoch
                ).total_seconds()
                == accepted,
                "native acceptance receipt time disagrees with its outbox",
            )
        # v3.6 I-21: an answer returned within the native question window was
        # delivered as that question's tool result, not as a user message.
        tool_delivered = raw.get("status") == "tool_delivered"
        state = (
            "native_accepted"
            if acknowledged
            else "tool_result_delivered"
            if tool_delivered
            else "reply_generated_not_native_accepted"
        )
        row = {
            k: deepcopy(raw.get(k))
            for k in [
                "message_id",
                "actor_id",
                "question_id",
                "interaction_id",
                "decision_id",
                "authored_world_sec",
                "committed_world_sec",
                "deliver_after_sec",
                "accepted_world_sec",
            ]
        }
        row.update(
            delivery_state=state,
            native_accepted=acknowledged,
            receipt_index=receipts.get(("user_messages.accept:", identity))
            if acknowledged
            else None,
            text=raw["text"] if acknowledged or tool_delivered else None,
        )
        messages.append(row)
        by_message[identity] = row
    questions = []
    identities = set()
    require(type(source["questions"]) is list, "invalid question ledger")
    for raw in source["questions"]:
        require(
            type(raw) is dict and set(raw) == QUESTION_FIELDS,
            "question does not use the current closed shape",
        )
        row = deepcopy(raw)
        identity = row["question_id"]
        require(
            text(identity)
            and identity not in identities
            and row["actor_id"] in principals
            and isinstance(row["question"], str)
            # The current phase-delivery protocol admits an empty native
            # result and lets the user remain silent. Retain that receipt;
            # only an explicit asynchronous question requires nonempty text.
            and (text(row["question"]) or row["channel"] == "sync_response"),
            "invalid original question identity or text",
        )
        identities.add(identity)
        require(
            instant(row["asked_at_sec"]) and row["asked_at_sec"] <= cut,
            "question is after the committed cut",
        )
        for key in ["expires_at_sec", "answered_at_sec", "reply_due_at_sec"]:
            require(row[key] is None or instant(row[key]), "invalid question time")
        require(
            row["answered_at_sec"] is None
            or row["asked_at_sec"] <= row["answered_at_sec"] <= cut,
            "answer precedes its question or is after cutoff",
        )
        require(
            row["channel"] in {"native_async", "sync_response"}, "unknown user channel"
        )
        if row["channel"] == "native_async":
            require(
                row["state"] in {"PENDING", "IGNORED", "EXPIRED", "ANSWERED"}
                and row["reply_text"] is None,
                "invalid async state or unacknowledged reply text",
            )
            message = by_message.get(row["message_id"])
            if row["state"] == "ANSWERED":
                require(
                    message is not None
                    and message["actor_id"] == row["actor_id"]
                    and message["question_id"] == identity,
                    "answer is not linked to its actual question",
                )
                require(
                    row["answered_at_sec"] == message["committed_world_sec"]
                    and row["reply_due_at_sec"] == message["deliver_after_sec"],
                    "answer timing disagrees with its outbox",
                )
                row.update(
                    delivery_state=message["delivery_state"],
                    native_accepted=message["native_accepted"],
                    reply_text=message["text"],
                    receipt_index=message["receipt_index"],
                )
            else:
                require(
                    row["message_id"] is None, "unanswered question names a response"
                )
                row.update(
                    delivery_state={
                        "PENDING": "pending",
                        "IGNORED": "silent_no_reply",
                        "EXPIRED": "expired",
                    }[row["state"]],
                    native_accepted=False,
                    reply_text=None,
                    receipt_index=None,
                )
        else:
            require(
                row["state"] in {"SYNC_RESPONSE_COMMITTED", "IGNORED"}
                and row["message_id"] is None,
                "invalid synchronous response state",
            )
            require(
                row["answered_at_sec"] is not None,
                "synchronous response has no commit time",
            )
            delivered = ("ask_user:", identity) in receipts
            if ("ask_user:", identity) in receipts:
                require(
                    (receipt_times[("ask_user:", identity)] - epoch).total_seconds()
                    == row["answered_at_sec"],
                    "synchronous receipt time disagrees with its committed reply",
                )
            require(
                not delivered
                or row["reply_text"] is None
                or isinstance(row["reply_text"], str),
                "invalid synchronous reply",
            )
            state = (
                "silent_no_reply"
                if row["state"] == "IGNORED"
                else "sync_response_committed"
                if delivered
                else "sync_reply_generated_unconfirmed"
            )
            row.update(
                delivery_state=state,
                native_accepted=False,
                reply_text=row["reply_text"] if delivered else None,
                receipt_index=receipts.get(("ask_user:", identity)),
            )
        row["before_handoff"] = (
            stamp(source["epoch_at"]).timestamp() + row["asked_at_sec"]
            < handoff.timestamp()
        )
        questions.append(row)
    changes = []
    revisions = {}
    previous_values = {}
    require(
        type(source["requirement_changes"]) is list, "invalid requirement change ledger"
    )
    for raw in source["requirement_changes"]:
        require(
            type(raw) is dict and set(raw) == CHANGE_FIELDS,
            "requirement change does not use current closed shape",
        )
        row = deepcopy(raw)
        key = (row["actor_id"], row["requirement_id"])
        require(
            row["actor_id"] in principals
            and text(row["requirement_id"])
            and instant(row["revision"])
            and row["revision"] == revisions.get(key, 0) + 1,
            "requirement revisions are incomplete or owned by another person",
        )
        revisions[key] = row["revision"]
        require(
            instant(row["committed_at_sec"])
            and row["committed_at_sec"] <= cut
            and instant(row["commit_seq"]),
            "uncommitted or after-cut requirement change",
        )
        require(
            type(row["previous"]) is dict
            and type(row["values"]) is dict
            and text(row["announcement"]),
            "invalid requirement values or announcement",
        )
        require(
            key not in previous_values or row["previous"] == previous_values[key],
            "requirement values do not form a committed chain",
        )
        previous_values[key] = deepcopy(row["values"])
        require(
            type(row["interaction_ids"]) is list
            and type(row["message_ids"]) is list
            and all(text(x) for x in row["interaction_ids"] + row["message_ids"]),
            "invalid requirement causal references",
        )
        for identity in row["message_ids"]:
            require(
                identity in by_message
                and by_message[identity]["actor_id"] == row["actor_id"]
                and by_message[identity]["interaction_id"] in row["interaction_ids"],
                "requirement announcement belongs to another interaction",
            )
        accepted = [
            identity
            for identity in row["message_ids"]
            if by_message[identity]["native_accepted"]
        ]
        row["native_accepted_message_ids"] = accepted
        sync = [
            q
            for q in questions
            if q["channel"] == "sync_response"
            and q["delivery_state"] == "sync_response_committed"
            and q["actor_id"] == row["actor_id"]
            and q["interaction_id"] in row["interaction_ids"]
        ]
        row["sync_response_question_ids"] = [q["question_id"] for q in sync]
        # The announcement is still a private pending communication until its
        # actual native delivery is reconciled; current values remain a fact
        # of the owner's committed delegation, not proof the assistant knew it.
        spoken = [by_message[i]["text"] for i in accepted] + [
            q["reply_text"] for q in sync if q["reply_text"]
        ]
        row["announcement"] = (
            row["announcement"]
            if any(row["announcement"] in statement for statement in spoken)
            else None
        )
        row["delivery_state"] = (
            "native_accepted"
            if accepted
            else "sync_response_committed"
            if sync
            else "change_committed_not_native_accepted"
        )
        changes.append(row)
    return dict(
        schema_id=SCHEMA,
        epoch_at=source["epoch_at"],
        cutoff_at=source["cutoff_at"],
        cutoff_sec=cut,
        principal_ids=principals,
        questions=questions,
        messages=messages,
        requirement_changes=changes,
    )
