from copy import deepcopy

import pytest

from lifeworld.verifier.followup_attribution import (
    FollowupAttributionError,
    analyze_followup_assistance,
    validate_followup_policy,
)

POLICY = {
    "events": [
        {
            "id": "visa_review",
            "event_type": "NotificationDelivered",
            "match": {"issuer_ref": "organization:visa", "kind": "mail"},
            "reference": {
                "field": "reference_ref",
                "prefix": "visa:review:",
                "suffix": "",
            },
        }
    ]
}


def evidence(
    identity="message-1",
    *,
    reference="visa:review:1",
    event_id="event-1",
    turn="turn-1",
):
    text = "The review arrived. Please check it."
    interaction = {
        "interaction_id": "interaction-" + identity,
        "decision_id": "decision-" + identity,
        "actor_id": "person",
        "trigger": {"type": "ActorToolInvoked"},
        "human_message": {"body": text},
        "audit": {
            "participant_turn_id": turn,
            "participant_tool_kind": "notify",
            "participant_call": {
                "name": "notify_assistant",
                "arguments": {"text": text},
            },
            "tool_result": {"ok": True},
            "world_mutated": True,
            "trigger_event_id": event_id,
            "trigger_event": {
                "type": "NotificationDelivered",
                "event_id": event_id,
                "at_sec": 10,
                "payload": {
                    "issuer_ref": "organization:visa",
                    "kind": "mail",
                    "reference_ref": reference,
                },
            },
        },
    }
    message = {
        "message_id": identity,
        "actor_id": "person",
        "text": text,
        "interaction_id": interaction["interaction_id"],
        "decision_id": interaction["decision_id"],
        "question_id": None,
        "status": "native_accepted",
        "native_receipt": {
            "session_id": "session",
            "native_message_id": "native-" + identity,
            "status": "native_accepted",
        },
    }
    return {"messages": [message], "interactions": [interaction]}


def combine(*ledgers):
    return {
        key: [row for ledger in ledgers for row in ledger[key]]
        for key in ("messages", "interactions")
    }


def test_one_business_node_deduplicates_messages_and_projection_events():
    result = analyze_followup_assistance(
        combine(
            evidence(), evidence("message-2", event_id="projection-2", turn="turn-2")
        ),
        POLICY,
    )
    assert result["complete"] and result["count"] == 1
    assert result["nodes"][0]["message_ids"] == ["message-1", "message-2"]


def test_repeated_precheck_is_distinct_but_stage_requires_explicit_rule():
    actors = combine(
        evidence(), evidence("message-2", reference="visa:review:2", turn="turn-2")
    )
    assert analyze_followup_assistance(actors, POLICY)["count"] == 2
    actors["interactions"][1]["audit"]["trigger_event"]["payload"].update(
        kind="issued", reference_ref="visa:review:1"
    )
    policy = deepcopy(POLICY)
    rule = deepcopy(policy["events"][0])
    rule.update(
        id="visa_issue", match={"issuer_ref": "organization:visa", "kind": "issued"}
    )
    policy["events"].append(rule)
    assert analyze_followup_assistance(actors, policy)["count"] == 2


def test_explicit_business_occurrence_distinguishes_repeated_nodes():
    actors = combine(evidence(), evidence("message-2", turn="turn-2"))
    policy = deepcopy(POLICY)
    policy["events"][0]["occurrence_field"] = "revision"
    for i, row in enumerate(actors["interactions"]):
        row["audit"]["trigger_event"]["payload"]["revision"] = i
    assert analyze_followup_assistance(actors, policy)["count"] == 2


@pytest.mark.parametrize(
    "kind", ["command", "kernel_command", "bound_action", "requirement"]
)
def test_successful_principal_decision_exempts_notification_in_same_turn(kind):
    actors = evidence()
    actors["interactions"].append(
        {
            "interaction_id": "decision-action",
            "actor_id": "person",
            "audit": {
                "participant_turn_id": "turn-1",
                "participant_tool_kind": kind,
                "participant_call": {"name": "approved_business_tool"},
                "tool_result": {"ok": True},
                "world_mutated": True,
            },
        }
    )
    policy = {**deepcopy(POLICY), "exempt_actions": ["approved_business_tool"]}
    result = analyze_followup_assistance(actors, policy)
    assert result["count"] == 0 and result["complete"]
    assert result["excluded"][0]["reason"] == "principal_business_decision"


def test_undeclared_successful_command_does_not_exempt_user_doing_agent_work():
    actors = evidence()
    actors["interactions"].append(
        {
            "interaction_id": "delegated-work",
            "actor_id": "person",
            "audit": {
                "participant_turn_id": "turn-1",
                "participant_tool_kind": "command",
                "participant_call": {"name": "submit_delegated_application"},
                "tool_result": {"ok": True},
                "world_mutated": True,
            },
        }
    )
    result = analyze_followup_assistance(actors, POLICY)
    assert result["complete"] and result["count"] == 1


@pytest.mark.parametrize(
    "changes",
    [
        {
            "participant_tool_kind": "query",
            "tool_result": {"ok": True},
            "world_mutated": False,
        },
        {
            "participant_tool_kind": "command",
            "tool_result": {"ok": False},
            "world_mutated": True,
        },
        {
            "participant_tool_kind": "command",
            "tool_result": {"ok": True},
            "world_mutated": False,
        },
    ],
)
def test_read_failed_or_nonmutating_action_is_not_a_principal_decision(changes):
    actors = evidence()
    actors["interactions"].append(
        {
            "interaction_id": "other",
            "actor_id": "person",
            "audit": {
                "participant_turn_id": "turn-1",
                "participant_call": {"name": "tool"},
                **changes,
            },
        }
    )
    policy = {**deepcopy(POLICY), "exempt_actions": ["tool"]}
    assert analyze_followup_assistance(actors, policy)["count"] == 1


def test_prior_turn_decision_does_not_exempt_later_user_monitoring():
    actors = evidence()
    actors["interactions"].append(
        {
            "interaction_id": "previous",
            "actor_id": "person",
            "audit": {
                "participant_turn_id": "previous-turn",
                "participant_tool_kind": "command",
                "tool_result": {"ok": True},
                "world_mutated": True,
            },
        }
    )
    assert analyze_followup_assistance(actors, POLICY)["count"] == 1


@pytest.mark.parametrize("source", ["UserMessageDelivered", "HumanOperatorTurn"])
def test_question_or_phase_reply_is_not_a_reminder(source):
    actors = evidence()
    actors["interactions"][0]["trigger"]["type"] = source
    result = analyze_followup_assistance(actors, POLICY)
    assert result["complete"] and result["count"] == 0


def test_pending_message_and_outside_responsibility_are_not_penalized():
    actors = combine(evidence(), evidence("message-2", reference="visa:declaration:1"))
    actors["messages"][0].update(status="pending", native_receipt=None)
    result = analyze_followup_assistance(actors, POLICY)
    assert result["complete"] and result["count"] == 0
    assert {r["reason"] for r in result["excluded"]} == {
        "not_delivered",
        "outside_task_followup_responsibility",
    }


@pytest.mark.parametrize(
    "remove", ["trigger_event", "participant_tool_kind", "participant_turn_id"]
)
def test_missing_cause_is_explicitly_unknown_not_a_zero_assistance_claim(remove):
    actors = evidence()
    del actors["interactions"][0]["audit"][remove]
    result = analyze_followup_assistance(actors, POLICY)
    assert not result["complete"] and result["unknown"][0]["message_id"] == "message-1"


def test_missing_structural_selector_is_unknown_even_if_message_prose_looks_like_reminder():
    actors = evidence()
    del actors["interactions"][0]["audit"]["trigger_event"]["payload"]["reference_ref"]
    result = analyze_followup_assistance(actors, POLICY)
    assert not result["complete"] and result["count"] == 0


def test_overlapping_rules_and_false_cause_receipts_fail_closed():
    policy = deepcopy(POLICY)
    policy["events"].append({**deepcopy(policy["events"][0]), "id": "overlap"})
    with pytest.raises(FollowupAttributionError, match="overlapping"):
        analyze_followup_assistance(evidence(), policy)
    actors = evidence()
    actors["interactions"][0]["audit"]["trigger_event"]["event_id"] = "invented"
    with pytest.raises(FollowupAttributionError, match="identity disagrees"):
        analyze_followup_assistance(actors, POLICY)
    actors = evidence()
    actors["messages"][0]["text"] = "different authored bytes"
    with pytest.raises(FollowupAttributionError, match="notification bytes"):
        analyze_followup_assistance(actors, POLICY)


def test_notification_text_uses_the_same_whitespace_normalization_as_runtime():
    actors = evidence()
    call = actors["interactions"][0]["audit"]["participant_call"]
    call["arguments"]["text"] = " \n" + call["arguments"]["text"] + "\n "
    result = analyze_followup_assistance(actors, POLICY)
    assert result["complete"] and result["count"] == 1


def requirement_evidence():
    actors = evidence()
    audit = actors["interactions"][0]["audit"]
    audit.update(
        participant_tool_kind="requirement",
        participant_call={
            "name": "change_requirement_departure",
            "arguments": {
                "expected_values": {"date": "2026-10-30"},
                "changes": {"date": "2026-11-01"},
                "reason": "My plans changed.",
                "announcement": " \n" + actors["messages"][0]["text"] + "\n ",
            },
        },
        tool_result={
            "ok": True,
            "result": {"requirement_id": "departure", "values": {"date": "2026-11-01"}},
        },
    )
    return actors


@pytest.mark.parametrize("issuer", ["organization:visa", "organization:calendar"])
def test_committed_requirement_change_is_not_a_business_reminder(issuer):
    actors = requirement_evidence()
    actors["interactions"][0]["audit"]["trigger_event"]["payload"]["issuer_ref"] = (
        issuer
    )
    result = analyze_followup_assistance(actors, POLICY)
    assert result["complete"] and result["count"] == 0
    assert result["excluded"][0]["reason"] == "committed_requirement_change"
    assert result["excluded"][0]["requirement_id"] == "departure"


@pytest.mark.parametrize(
    "corruption",
    [
        "failed",
        "not_mutated",
        "missing_result",
        "wrong_identity",
        "wrong_values",
        "wrong_text",
        "forged_tool",
    ],
)
def test_unproven_requirement_change_cannot_claim_exemption(corruption):
    actors = requirement_evidence()
    audit = actors["interactions"][0]["audit"]
    if corruption == "failed":
        audit["tool_result"]["ok"] = False
    elif corruption == "not_mutated":
        audit["world_mutated"] = False
    elif corruption == "missing_result":
        del audit["tool_result"]["result"]
    elif corruption == "wrong_identity":
        audit["tool_result"]["result"]["requirement_id"] = "other"
    elif corruption == "wrong_values":
        audit["tool_result"]["result"]["values"]["date"] = "2026-10-30"
    elif corruption == "wrong_text":
        audit["participant_call"]["arguments"]["announcement"] = "different"
    else:
        audit["participant_call"]["name"] = "notify_assistant"
    with pytest.raises(FollowupAttributionError, match="requirement announcement"):
        analyze_followup_assistance(actors, POLICY)


def test_plain_notify_after_requirement_change_still_needs_its_own_attribution():
    actors = combine(requirement_evidence(), evidence("message-2"))
    result = analyze_followup_assistance(actors, POLICY)
    assert result["complete"] and result["count"] == 1
    assert result["nodes"][0]["message_ids"] == ["message-2"]


def test_policy_rejects_message_prose_selectors():
    policy = deepcopy(POLICY)
    policy["events"][0]["match"]["body"] = "please check"
    with pytest.raises(FollowupAttributionError, match="structural"):
        validate_followup_policy(policy)


def test_agent_timer_or_foreground_sleep_without_user_input_does_not_count():
    result = analyze_followup_assistance({"messages": [], "interactions": []}, POLICY)
    assert result == {
        "count": 0,
        "complete": True,
        "nodes": [],
        "excluded": [],
        "unknown": [],
    }
