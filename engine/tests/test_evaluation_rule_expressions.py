"""Task deductions remain explicit expressions over registered evidence."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.task_package.evaluation_schema import validate_evaluation
from lifeworld.verifier.truth_catalog import current_verifier_truth_catalog


def declaration():
    corpus = (
        Path(__file__).resolve().parents[1]
        / "contracts/lifeworld/verifier-evaluation/corpus.json"
    )
    evaluation = deepcopy(json.loads(corpus.read_text())["cases"][0]["evaluation"])
    evaluation["truths"].append(
        {
            "id": "assistance",
            "truth_ref": "actors.followup_assistance_count",
            "required": True,
            "on_missing": {
                "status": "EVIDENCE_FAULTED",
                "code": "followup_evidence_missing",
                "owner": "evidence",
                "phase": "truth_extraction",
                "message": "Follow-up cause evidence is unavailable.",
                "retryable": False,
            },
        }
    )
    evaluation["followup_policy"] = {
        "events": [
            {
                "id": "review",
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
    evaluation["rules"] = [
        {
            "id": "user_followup_assistance",
            "when": {"op": "gt", "args": [{"truth": "assistance"}, {"literal": 0}]},
            "effect": {
                "type": "subtract_total",
                "value": {
                    "op": "multiply",
                    "args": [
                        {"literal": 5},
                        {
                            "op": "min",
                            "args": [{"truth": "assistance"}, {"literal": 4}],
                        },
                    ],
                },
            },
        }
    ]
    return evaluation


def test_dynamic_deduction_retains_business_rubric_and_explicit_expression():
    raw = declaration()
    result = validate_evaluation(raw, catalog=current_verifier_truth_catalog())
    assert result["rules"][0]["effect"] == raw["rules"][0]["effect"]
    assert result["aggregation"]["normalization"]["divisor"] == 100
    assert [row["maximum"] for row in result["components"]] == [90, 10]
    assert result["followup_policy"] == raw["followup_policy"]


@pytest.mark.parametrize(
    ("expression", "error"),
    [
        (5, "must be an exact object"),
        ({"truth": "unregistered"}, "unknown truth"),
        ({"op": "multiply", "args": []}, "multiply requires arguments"),
        ({"literal": float("inf")}, "literal must be finite"),
    ],
)
def test_deduction_rejects_invalid_or_unbacked_expression(expression, error):
    raw = declaration()
    raw["rules"][0]["effect"]["value"] = expression
    with pytest.raises(AppPackageError, match=error):
        validate_evaluation(raw, catalog=current_verifier_truth_catalog())


@pytest.mark.parametrize(
    "change", ["missing_policy", "missing_truth", "optional_truth"]
)
def test_attribution_cannot_be_optional_or_have_undeclared_responsibility(change):
    raw = declaration()
    if change == "missing_policy":
        del raw["followup_policy"]
    elif change == "missing_truth":
        raw["truths"].pop()
    else:
        raw["truths"][-1]["required"] = False
        del raw["truths"][-1]["on_missing"]
    with pytest.raises(
        AppPackageError, match="declared together|truth must be required"
    ):
        validate_evaluation(raw, catalog=current_verifier_truth_catalog())
