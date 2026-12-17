"""Independent execution and business outcomes for one authorized attempt."""

import math


def _object(value):
    return value if isinstance(value, dict) else {}


def compact_verifier_result(value):
    """Keep the catalog's authoritative verdict without retaining private truth."""
    if not isinstance(value, dict):
        return value
    result = {
        "rewards": {
            "lifeworld_score": _object(value.get("rewards")).get("lifeworld_score")
        }
    }
    if "score_breakdown" in value:
        card = value["score_breakdown"]
        result["score_breakdown"] = (
            {
                key: card[key]
                for key in ("schema_id", "valid", "task_success", "normalized_score")
                if key in card
            }
            if isinstance(card, dict)
            else card
        )
    return result


def project_outcome(row, result, score, *, infrastructure_faults, warnings):
    execution = result.get("status") or row.get("trial_status")
    if (
        isinstance(row.get("trial_status"), str)
        and row["trial_status"] in infrastructure_faults
    ):
        execution = row["trial_status"]
    if not isinstance(execution, str):
        execution = None
    failures = row.get("trial_failures", result.get("failures", []))
    reasons = []
    if isinstance(failures, list):
        for failure in failures[:64]:
            if not isinstance(failure, dict) or not isinstance(
                failure.get("code"), str
            ):
                continue
            reasons.append(
                {
                    key: failure[key]
                    for key in ("code", "owner", "phase")
                    if isinstance(failure.get(key), str)
                }
            )
    verifier = _object(row.get("verifier_result"))
    card = verifier.get(
        "score_breakdown", _object(result.get("verifier_result")).get("score_breakdown")
    )
    valid, success = None, None
    if card is not None:
        card = _object(card)
        normalized = card.get("normalized_score")
        if (
            card.get("schema_id") != "lifeworld.scorecard"
            or type(card.get("valid")) is not bool
        ):
            warnings.append("业务评分卡格式无效")
            valid = False
        elif card["valid"] is False:
            valid = False
        elif (
            # A task without required success items (e.g. Judge-reviewed
            # tasks) publishes task_success=None: business success is unknown,
            # the score is still valid. Only a non-bool, non-null value is bad.
            not (card.get("task_success") is None or type(card.get("task_success")) is bool)
            or type(normalized) not in {int, float}
            or not 0 <= normalized <= 1
            or score is None
            or not math.isclose(normalized, score, rel_tol=0, abs_tol=1e-9)
        ):
            warnings.append("业务评分卡与有效分数不一致")
            valid = False
        else:
            valid, success = True, card["task_success"]
    if execution in infrastructure_faults:
        valid, success = False, None
    return {
        "execution_status": execution,
        "termination_reasons": reasons,
        "evaluation_valid": valid,
        # Never infer business success from a high score or execution status.
        "task_success": success,
    }
