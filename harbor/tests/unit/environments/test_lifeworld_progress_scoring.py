import pytest

from tests.unit.environments.test_lifeworld_record_cardinality import (
    inputs,
    message_inputs,
)
from tests.unit.environments.test_lifeworld_success_criteria import verify


@pytest.mark.parametrize(
    "count,kept,score", [(0, True, 0), (0, False, 0), (1, True, 1), (1, False, 0.5)]
)
def test_preservation_only_earns_credit_after_an_achievement(
    tmp_path, count, kept, score
):
    evaluation, evidence = inputs(count)
    evaluation["components"][0]["maximum"] = 2
    evaluation["aggregation"]["normalization"]["divisor"] = 2
    evaluation["components"][0]["items"].append(
        {
            "id": "keep",
            "method": "binary",
            "points": 1,
            "credit": "preservation",
            "condition": {"literal": kept},
        }
    )
    reward, card = verify(tmp_path, evaluation, evidence)
    assert card["valid"] and reward["reward"] == score


def test_ineligible_judge_is_not_called_and_cannot_give_opening_credit(tmp_path):
    from harbor.environments.lifeworld.record_contract import digest

    evaluation, evidence, selector = message_inputs()
    evidence["record_truths"]["values"] = {
        "messages": {
            "value": [],
            "selector_digest": digest(selector),
            "provenance": {"matched_count": 0},
        }
    }
    evaluation["components"][0]["items"][0]["when"] = {"literal": False}
    reward, card = verify(tmp_path, evaluation, evidence, judge=None)
    assert reward["reward"] == 0 and card["valid"]
    assert not card["llm_judge"]
    assert card["components"]["business"]["items"][0]["status"] == "not_eligible"


def test_only_preservation_is_an_invalid_evaluation(tmp_path):
    evaluation, evidence = inputs(1)
    evaluation["components"][0]["items"][0]["credit"] = "preservation"
    reward, card = verify(tmp_path, evaluation, evidence)
    assert reward is None and card["status"] == "EVALUATOR_FAULTED"


def test_unknown_eligibility_truth_fails_closed(tmp_path):
    evaluation, evidence = inputs(1)
    evaluation["components"][0]["items"][0]["when"] = {"truth": "unknown"}
    reward, card = verify(tmp_path, evaluation, evidence)
    assert reward is None and card["status"] == "EVALUATOR_FAULTED"
