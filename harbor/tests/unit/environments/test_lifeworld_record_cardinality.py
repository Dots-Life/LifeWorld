"""Explicit optional cardinality is scoreable; malformed selectors still fail."""

from copy import deepcopy

import pytest

from harbor.environments.lifeworld.record_contract import digest
from harbor.environments.lifeworld.verifier import LifeWorldTaskVerifier


def inputs(count):
    source = {"kind": "package", "instance_id": "office", "record_type": "orders"}
    select = {
        "source": source,
        "where": {},
        "field": "status",
        "reducer": "single",
        "at": "current",
    }
    number = {**select, "field": "", "reducer": "count"}
    evaluation = {
        "schema_id": "lifeworld.verifier-evaluation",
        "truths": [
            {"id": "count", "record": number, "required": False},
            {"id": "status", "record": select, "required": False},
        ],
        "components": [
            {
                "id": "business",
                "description": "唯一订单完成",
                "maximum": 1,
                "items": [
                    {
                        "id": "complete",
                        "method": "binary",
                        "points": 1,
                        "description": "唯一订单完成",
                        "condition": {
                            "op": "and",
                            "args": [
                                {
                                    "op": "eq",
                                    "args": [{"truth": "count"}, {"literal": 1}],
                                },
                                {
                                    "op": "eq",
                                    "args": [{"truth": "status"}, {"literal": "ready"}],
                                },
                            ],
                        },
                    }
                ],
            }
        ],
        "rules": [],
        "aggregation": {
            "component_method": "sum",
            "rule_order": "declared",
            "normalization": {"method": "divide", "divisor": 1, "clamp": [0, 1]},
        },
    }
    status = "source_empty" if count == 0 else "matched" if count == 1 else "ambiguous"
    evidence = {
        "components": {"failure_count": 0, "active_count": 0, "failures": []},
        "task_id": "one-order",
        "record_truths": {
            "schema_id": "lifeworld.record-truth-projection",
            "task_id": "one-order",
            "values": {
                "count": {
                    "value": count,
                    "selector_digest": digest(number),
                    "provenance": {"matched_count": count},
                },
                "status": {
                    "value": "ready" if count == 1 else None,
                    "selector_digest": digest(select),
                    "provenance": {"matched_count": count, "selection_status": status},
                },
            },
        },
    }
    return evaluation, evidence


@pytest.mark.parametrize("count", [0, 1, 2])
def test_optional_single_record_is_normal_scoring_for_zero_one_or_many(tmp_path, count):
    evaluation, evidence = inputs(count)
    rewards, scorecard = LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "delivery.jsonl",
    ).evaluate()
    assert scorecard["status"] == "SCORED" and scorecard["valid"]
    assert scorecard["failures"] == []
    assert rewards["lifeworld_score"] == (1 if count == 1 else 0)
    if count == 2:
        row = next(x for x in scorecard["truth_extraction"] if x["id"] == "status")
        assert row["source_evidence"]["provenance"]["selection_status"] == "ambiguous"


def test_optional_single_does_not_accept_an_invalid_selector_contract(tmp_path):
    evaluation, evidence = inputs(2)
    evaluation = deepcopy(evaluation)
    evaluation["truths"][1]["record"]["field"] = ""
    rewards, scorecard = LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "delivery.jsonl",
    ).evaluate()
    assert rewards is None
    assert scorecard["status"] == "EVALUATOR_FAULTED"
    assert scorecard["failures"][0]["code"] == "invalid_evaluation_contract"


def message_inputs():
    evaluation, evidence = inputs(0)
    selector = {
        "source": {
            "kind": "events",
            "instance_id": "",
            "event_type": "CommunicationMessageDelivered",
        },
        "where": {"/payload/sender_ref": "npc", "/payload/recipient_ref": "customer"},
        "field": "/payload/body",
        "reducer": "list",
        "at": "current",
    }
    evaluation["truths"] = [{"id": "messages", "record": selector, "required": False}]
    evaluation["components"][0]["items"] = [
        {
            "id": "notice",
            "method": "llm_judge",
            "points": 1,
            "evidence_truths": ["messages"],
            "grounding_truths": ["messages"],
            "rubric": [
                {
                    "id": "complete",
                    "max_points": 1,
                    "instruction": "Check the actual delivered notice.",
                }
            ],
        }
    ]
    return evaluation, evidence, selector


class MessageJudge:
    def __init__(self):
        self.seen = []
        self.items = []

    def judge(self, *, item, evidence):
        self.seen.append(evidence)
        self.items.append(item)
        return {
            "criteria": [
                {
                    "id": "complete",
                    "score": int(bool(evidence["messages"])),
                    "reason": "Unit fixture inspects actual delivered evidence.",
                    "evidence_refs": ["messages"],
                }
            ],
            "overall_reason": "Unit fixture.",
            "audit": {"model": "unit-only"},
        }


@pytest.mark.parametrize("send", [False, True])
def test_engine_message_list_reaches_harbor_judge(tmp_path, send):
    from lifeworld.verifier.record_projection import project_record_truths
    from lifeworld.core.world import World
    from lifeworld.domain.communication import CommunicationSystem
    from lifeworld.kernel import CommandEnvelope

    world = World(seed=45)
    world.register_system(CommunicationSystem(world.ctx))
    if send:
        result = world.kernel.execute_batch(
            (
                CommandEnvelope(
                    "communication.message.send",
                    {
                        "message_id": "one",
                        "recipient_ref": "customer",
                        "body": "已完成预约",
                        "delivery_delay_sec": 1,
                    },
                    actor_ref="npc",
                    source="test",
                    aggregate_ref="message:one",
                ),
            )
        )
        assert result.ok
    world.settle_until(2)
    evaluation, evidence, selector = message_inputs()
    evidence["record_truths"] = project_record_truths(
        world, {"messages": selector}, "npc", "one-order"
    )
    judge = MessageJudge()
    rewards, scorecard = LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "delivery.jsonl",
        judge=judge,
        task_instruction="Check that the customer received the actual delivered notice.",
    ).evaluate()
    assert scorecard["status"] == "SCORED", scorecard["failures"]
    assert judge.seen == [{"messages": ["已完成预约"] if send else []}]
    context = judge.items[0]["judge_context"]
    assert context["task"]["instruction"].startswith("Check that the customer")
    assert context["evidence"]["messages"]["evidence_class"] == "authoritative_world"
    assert context["evidence"]["messages"]["semantic"]["kind"] == "world_record"
    assert (
        context["evidence"]["messages"]["source"]["source"]
        == "engine_record_projection"
    )
    assert rewards["lifeworld_score"] == int(send)


@pytest.mark.parametrize(
    "reducer,value",
    [("single", ["ready"]), ("list", "ready"), ("list", [{"body": "ready"}])],
)
def test_optional_corrupt_record_faults_without_judging(tmp_path, reducer, value):
    evaluation, evidence, selector = message_inputs()
    selector["reducer"] = reducer
    evidence["record_truths"]["values"] = {
        "messages": {
            "selector_digest": digest(selector),
            "value": value,
            "provenance": {},
        }
    }
    judge = MessageJudge()
    rewards, scorecard = LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "delivery.jsonl",
        judge=judge,
    ).evaluate()
    assert rewards is None and scorecard["status"] == "EVIDENCE_FAULTED"
    assert scorecard["failures"][0]["code"] == "invalid_record_evidence"
    assert scorecard["truth_extraction"][0]["status"] == "invalid_evidence"
    assert judge.seen == []
