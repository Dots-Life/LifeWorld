"""Follow-up scoring requires both business causality and native acceptance."""

from copy import deepcopy
import hashlib
import json

import pytest

from harbor.environments.lifeworld.verifier import TypedTruthResolver
from tests.unit.environments.test_lifeworld_followup_penalty import penalty_inputs
from tests.unit.environments.test_lifeworld_success_criteria import verify


POLICY = {
    "exempt_actions": ["approve_fee"],
    "events": [
        {
            "id": "application_result",
            "event_type": "NotificationDelivered",
            "match": {"issuer_ref": "application-office", "kind": "mail"},
            "reference": {
                "field": "reference_ref",
                "prefix": "application:",
                "suffix": ":result",
            },
        }
    ],
}


def actor_evidence():
    receipt = {
        "session_id": "native-session",
        "native_message_id": "native-event-1",
        "status": "native_accepted",
    }
    message = {
        "message_id": "message-1",
        "sequence": 1,
        "text": "Please check the application result.",
        "actor_id": "principal",
        "decision_id": "decision-1",
        "interaction_id": "interaction-1",
        "question_id": None,
        "status": "native_accepted",
        "native_receipt": receipt,
    }
    interaction = {
        "interaction_id": "interaction-1",
        "actor_id": "principal",
        "decision_id": "decision-1",
        "trigger": {"type": "ActorToolInvoked", "event_id": "notify-1"},
        "human_message": {"body": message["text"]},
        "audit": {
            "participant_call": {
                "name": "notify_assistant",
                "arguments": {"text": message["text"]},
            },
            "participant_tool_kind": "notify",
            "participant_turn_id": "turn-1",
            "world_mutated": True,
            "tool_result": {"ok": True},
            "trigger_event_id": "notification-1",
            "trigger_event": {
                "type": "NotificationDelivered",
                "event_id": "notification-1",
                "at_sec": 120,
                "payload": {
                    "issuer_ref": "application-office",
                    "kind": "mail",
                    "reference_ref": "application:42:result",
                },
            },
        },
    }
    return {"messages": [message], "interactions": [interaction]}


def native_delivery(path, actors):
    rows = []
    for message in actors["messages"]:
        if message["status"] != "native_accepted":
            continue
        identity = {
            "message_id": message["message_id"],
            "sequence": message["sequence"],
        }
        digest = hashlib.sha256(
            json.dumps(
                [
                    message["message_id"],
                    message["sequence"],
                    message["text"],
                    message.get("question_id"),
                ],
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        rows.extend(
            [
                {**identity, "digest": digest, **message["native_receipt"]},
                {**identity, "status": "source_acknowledged"},
            ]
        )
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def resolver(tmp_path, actors):
    path = tmp_path / "native-user-delivery.jsonl"
    native_delivery(path, actors)
    return TypedTruthResolver(
        {"actors": actors}, tmp_path, path, followup_policy=POLICY
    )


def test_followup_has_business_node_and_reconciled_native_receipt(tmp_path):
    actors = actor_evidence()
    count, source = resolver(tmp_path, actors).resolve(
        "actors.followup_assistance_count"
    )
    assert count == 1
    assert source["native_delivery"]["controller_reconciled_count"] == 1
    assert source["attribution"]["nodes"][0]["message_ids"] == ["message-1"]
    assert source["attribution"]["nodes"][0]["trigger_event_ids"] == ["notification-1"]


@pytest.mark.parametrize("same_node, expected", [(True, 1), (False, 2)])
def test_multiple_reminders_are_counted_by_business_node(tmp_path, same_node, expected):
    actors = actor_evidence()
    message = deepcopy(actors["messages"][0])
    message.update(
        message_id="message-2",
        sequence=2,
        decision_id="decision-2",
        interaction_id="interaction-2",
    )
    message["native_receipt"]["native_message_id"] = "native-event-2"
    interaction = deepcopy(actors["interactions"][0])
    interaction.update(interaction_id="interaction-2", decision_id="decision-2")
    audit = interaction["audit"]
    audit.update(participant_turn_id="turn-2", trigger_event_id="notification-2")
    audit["trigger_event"]["event_id"] = "notification-2"
    if not same_node:
        audit["trigger_event"]["payload"]["reference_ref"] = "application:43:result"
    actors["messages"].append(message)
    actors["interactions"].append(interaction)
    count, source = resolver(tmp_path, actors).resolve(
        "actors.followup_assistance_count"
    )
    assert count == expected
    assert source["native_delivery"]["controller_reconciled_count"] == 2


@pytest.mark.parametrize("kind", ["authorization", "question", "pending"])
def test_required_user_decisions_answers_and_undelivered_messages_are_excluded(
    tmp_path, kind
):
    actors = actor_evidence()
    if kind == "authorization":
        interaction = deepcopy(actors["interactions"][0])
        interaction["interaction_id"] = "authorize-interaction"
        interaction["audit"]["participant_tool_kind"] = "command"
        interaction["audit"]["participant_call"] = {"name": "approve_fee"}
        actors["interactions"].append(interaction)
    elif kind == "question":
        actors["messages"][0]["question_id"] = "question-1"
        actors["interactions"][0]["trigger"]["type"] = "UserMessageDelivered"
    else:
        actors["messages"][0].update(status="pending", native_receipt=None)
    count, source = resolver(tmp_path, actors).resolve(
        "actors.followup_assistance_count"
    )
    assert count == 0
    assert source["attribution"]["complete"]
    assert len(source["attribution"]["excluded"]) == 1


@pytest.mark.parametrize("damage", ["missing", "receipt", "text", "acknowledgement"])
def test_engine_projection_cannot_bypass_native_delivery_evidence(tmp_path, damage):
    actors = actor_evidence()
    resolved = resolver(tmp_path, actors)
    # Even an asserted world projection must undergo the controller-owned check.
    resolved.projected["actors.followup_assistance_count"] = {"value": 0}
    if damage == "missing":
        resolved.native_input_path.unlink()
    elif damage == "receipt":
        actors["messages"][0]["native_receipt"]["native_message_id"] = "other-event"
    elif damage == "text":
        actors["messages"][0]["text"] = "Changed after acceptance."
    else:
        first = resolved.native_input_path.read_text().splitlines()[0]
        resolved.native_input_path.write_text(first + "\n")
    with pytest.raises(ValueError):
        resolved.resolve("actors.followup_assistance_count")


def test_missing_business_cause_is_not_reported_as_zero_assistance(tmp_path):
    actors = actor_evidence()
    del actors["interactions"][0]["audit"]["trigger_event"]
    with pytest.raises(ValueError, match="complete causal evidence"):
        resolver(tmp_path, actors).resolve("actors.followup_assistance_count")


def test_followup_truth_requires_a_task_owned_policy(tmp_path):
    resolved = resolver(tmp_path, actor_evidence())
    resolved.followup_policy = None
    with pytest.raises(ValueError, match="declared task policy"):
        resolved.resolve("actors.followup_assistance_count")


@pytest.mark.parametrize("missing_cause", [False, True])
def test_declared_followup_truth_drives_scoring_with_its_receipt_evidence(
    tmp_path, missing_cause
):
    evaluation, evidence = penalty_inputs(1, earned=70)
    evaluation["followup_policy"] = POLICY
    evaluation["truths"][-1] = {
        "id": "followups",
        "truth_ref": "actors.followup_assistance_count",
        "required": True,
        "on_missing": {
            "status": "EVIDENCE_FAULTED",
            "code": "followup_evidence_missing",
            "owner": "evidence",
            "phase": "truth_extraction",
            "message": "Follow-up attribution evidence is incomplete.",
            "retryable": False,
        },
    }
    actors = actor_evidence()
    actors.update(failure_count=0, model_service_failure_count=0, failures=[])
    evidence["actors"] = actors
    if missing_cause:
        del actors["interactions"][0]["audit"]["trigger_event"]
    native_delivery(tmp_path / "delivery.jsonl", actors)
    reward, card = verify(tmp_path, evaluation, evidence)
    if missing_cause:
        assert reward is None and not card["valid"]
        assert any(
            failure["code"] == "followup_evidence_missing"
            for failure in card["failures"]
        )
    else:
        assert reward["reward"] == 0.65
        assert card["truth"]["followups"] == 1
        source = card["truth_extraction"][-1]["source_evidence"]
        assert source["native_delivery"]["controller_reconciled_count"] == 1
        assert source["attribution"]["nodes"][0]["reference"] == "application:42:result"
