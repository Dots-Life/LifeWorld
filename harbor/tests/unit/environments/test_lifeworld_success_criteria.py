from copy import deepcopy

import pytest

from harbor.environments.lifeworld.verifier import (
    LifeWorldTaskVerifier,
    evaluate_expression,
)
from harbor.environments.lifeworld.record_contract import digest
from tests.unit.environments.test_lifeworld_record_cardinality import (
    inputs,
    message_inputs,
    MessageJudge,
)


def verify(tmp_path, evaluation, evidence, judge=None):
    return LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "delivery.jsonl",
        judge=judge,
    ).evaluate()


def test_partial_points_cannot_replace_a_required_result(tmp_path):
    evaluation, evidence = inputs(0)
    component = evaluation["components"][0]
    component["maximum"] = 10
    component["items"].append(
        {"id": "other", "method": "binary", "points": 9, "condition": {"literal": True}}
    )
    evaluation["aggregation"]["normalization"]["divisor"] = 10
    evaluation["aggregation"]["success_items"] = [
        {"component": "business", "item": "complete"}
    ]
    reward, card = verify(tmp_path, evaluation, evidence)
    assert reward["reward"] == 0.9 and card["task_success"] is False
    assert (
        card["success_criteria"]["incomplete_items"]
        == evaluation["aggregation"]["success_items"]
    )
    ready = inputs(1)[1]
    assert verify(tmp_path, evaluation, ready)[1]["task_success"] is True
    broken = deepcopy(ready)
    broken["record_truths"]["values"]["status"]["value"] = {}
    reward, card = verify(tmp_path, evaluation, broken)
    assert reward is None and card["task_success"] is None


@pytest.mark.parametrize(
    "references", [[], [{"component": "business", "item": "absent"}]]
)
def test_invalid_success_references_fail_at_configuration(tmp_path, references):
    evaluation, evidence = inputs(1)
    evaluation["aggregation"]["success_items"] = references
    reward, card = verify(tmp_path, evaluation, evidence)
    assert reward is None and card["status"] == "EVALUATOR_FAULTED"


def test_undeclared_success_is_not_inferred_from_score(tmp_path):
    evaluation, evidence = inputs(1)
    assert verify(tmp_path, evaluation, evidence)[1]["task_success"] is None


def test_zero_total_violation_rule_disqualifies_task_success(tmp_path):
    evaluation, evidence = inputs(1)
    evaluation["aggregation"]["success_items"] = [
        {"component": "business", "item": "complete"}
    ]
    evaluation["rules"] = [
        {
            "id": "unauthorized_payment",
            "when": {"literal": True},
            "effect": {"type": "set_total", "value": 0},
        }
    ]
    reward, card = verify(tmp_path, evaluation, evidence)
    assert reward["reward"] == 0.0
    assert card["task_success"] is False
    assert card["success_criteria"]["disqualifying_rules"] == ["unauthorized_payment"]


@pytest.mark.parametrize(
    "value,valid",
    [
        ([], True),
        ([{"body": "ready", "sender": "npc"}], True),
        ([{"body": "ready"}], False),
        ([{"body": {}, "sender": "npc"}], False),
    ],
)
def test_typed_record_collections_keep_identity_and_content_together(
    tmp_path, value, valid
):
    evaluation, evidence, selector = message_inputs()
    selector.update(reducer="records", field=["body", "sender"])
    evidence["record_truths"]["values"] = {
        "messages": {
            "selector_digest": digest(selector),
            "value": value,
            "provenance": {},
        }
    }
    judge = MessageJudge()
    reward, card = verify(tmp_path, evaluation, evidence, judge)
    assert card["valid"] is valid
    if valid:
        assert judge.seen == [{"messages": value}]
    else:
        assert reward is None and judge.seen == []


@pytest.mark.parametrize("operator", ["lt", "lte", "gt", "gte"])
def test_absent_business_record_is_unsatisfied_not_an_evaluator_crash(operator):
    expression = {"op": operator, "args": [{"truth": "missing"}, {"literal": 100}]}
    assert evaluate_expression(expression, {"missing": None}) is False
    expression["args"][0] = {
        "op": "subtract",
        "args": [{"truth": "missing"}, {"literal": 5}],
    }
    assert evaluate_expression(expression, {"missing": None}) is False
