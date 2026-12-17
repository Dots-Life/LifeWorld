"""Declared follow-up penalties subtract earned points and retain their evidence."""

import pytest

from harbor.environments.lifeworld.verifier import evaluate_expression
from tests.unit.environments.test_lifeworld_record_cardinality import inputs
from tests.unit.environments.test_lifeworld_success_criteria import verify


def penalty_inputs(count, *, earned=100):
    evaluation, evidence = inputs(1)
    component = evaluation["components"][0]
    component["maximum"] = 100
    component["items"][0]["points"] = earned
    if earned < 100:
        component["items"].append(
            {
                "id": "unfinished",
                "method": "binary",
                "points": 100 - earned,
                "condition": {"literal": False},
            }
        )
    evaluation["aggregation"]["normalization"]["divisor"] = 100
    evaluation["aggregation"]["success_items"] = [
        {"component": "business", "item": "complete"}
    ]
    evaluation["truths"].append(
        {
            "id": "followups",
            "expression": {"literal": count},
            "required": False,
        }
    )
    evaluation["rules"] = [
        {
            "id": "followup_assistance",
            "when": {"literal": True},
            "effect": {
                "type": "subtract_total",
                "value": {
                    "op": "multiply",
                    "args": [
                        {
                            "op": "min",
                            "args": [{"truth": "followups"}, {"literal": 4}],
                        },
                        {"literal": 100},
                        {"literal": 0.05},
                    ],
                },
            },
        }
    ]
    return evaluation, evidence


@pytest.mark.parametrize(
    "count,earned,expected,requested,applied",
    [
        (0, 100, 1, 0, 0),
        (1, 100, 0.95, 5, 5),
        (4, 100, 0.8, 20, 20),
        (9, 100, 0.8, 20, 20),
        (4, 70, 0.5, 20, 20),
        (4, 12, 0, 20, 12),
    ],
)
def test_penalty_is_a_bounded_deduction_from_actual_earned_score(
    tmp_path, count, earned, expected, requested, applied
):
    evaluation, evidence = penalty_inputs(count, earned=earned)
    reward, card = verify(tmp_path, evaluation, evidence)
    assert reward == {"reward": expected, "lifeworld_score": expected}
    assert card["valid"] and card["task_success"]
    assert card["components"]["business"]["score"] == earned
    assert card["rules"][0]["total_deduction"] == {
        "requested": requested,
        "applied": applied,
    }
    assert card["total"] == max(0, earned - requested)


def test_penalty_obeys_declared_rule_order(tmp_path):
    evaluation, evidence = penalty_inputs(4)
    evaluation["rules"].insert(
        0,
        {
            "id": "other_constraint",
            "when": {"literal": True},
            "effect": {"type": "cap_total", "value": 70},
        },
    )
    reward, card = verify(tmp_path, evaluation, evidence)
    assert reward["reward"] == 0.5
    assert [rule["total_after"] for rule in card["rules"]] == [70, 50]


@pytest.mark.parametrize("value", [None, True, "5", -1])
def test_unusable_penalty_cannot_publish_an_undiscounted_reward(tmp_path, value):
    evaluation, evidence = penalty_inputs(1)
    evaluation["rules"][0]["effect"]["value"] = {"literal": value}
    reward, card = verify(tmp_path, evaluation, evidence)
    assert reward is None
    assert card["status"] == "EVALUATOR_FAULTED"
    assert card["failures"][0]["code"] == "rule_effect_evaluation_failed"
    assert "effect_error" in card["rules"][0]


def test_overflowing_penalty_is_an_evaluator_fault(tmp_path):
    evaluation, evidence = penalty_inputs(1)
    evaluation["rules"][0]["effect"]["value"] = {
        "op": "multiply",
        "args": [{"literal": 1e308}, {"literal": 1e308}],
    }
    reward, card = verify(tmp_path, evaluation, evidence)
    assert reward is None
    assert card["failures"][0]["code"] == "rule_effect_evaluation_failed"


def test_inactive_penalty_does_not_require_an_unused_value(tmp_path):
    evaluation, evidence = penalty_inputs(None)
    evaluation["rules"][0]["when"] = {"literal": False}
    reward, card = verify(tmp_path, evaluation, evidence)
    assert reward["reward"] == 1
    assert "total_deduction" not in card["rules"][0]


def test_multiply_preserves_optional_absence_and_rejects_text_or_boolean():
    expression = {"op": "multiply", "args": [{"truth": "a"}, {"literal": 5}]}
    assert evaluate_expression(expression, {"a": None}) is None
    for value in ["2", True]:
        with pytest.raises(ValueError, match="numeric operands"):
            evaluate_expression(expression, {"a": value})
