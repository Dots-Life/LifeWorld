"""Known collection shapes fail authoring before an invalid scoring operation."""

from copy import deepcopy
import json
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
    return deepcopy(
        next(
            case["evaluation"]
            for case in json.loads(corpus.read_text())["cases"]
            if case["id"] == "valid-list-membership"
        )
    )


def validate(value):
    return validate_evaluation(value, catalog=current_verifier_truth_catalog())


def test_derived_collection_preserves_membership_shape():
    raw = declaration()
    raw["truths"].append(
        {"id": "digests", "expression": {"truth": "bank_digest"}, "required": False}
    )
    condition = raw["components"][0]["items"][0]["condition"]
    condition["args"][0] = {"truth": "digests"}
    assert validate(raw)["components"][0]["items"][0]["condition"] == condition
    condition["op"] = "starts_with"
    with pytest.raises(AppPackageError, match="starts_with cannot search a list"):
        validate(raw)


@pytest.mark.parametrize(
    "location", ["truth", "when", "condition", "rule", "deduction"]
)
def test_invalid_nested_member_is_rejected_in_every_expression_position(location):
    raw = declaration()
    invalid = {
        "op": "contains",
        "args": [{"literal": "hash"}, {"truth": "bank_digest"}],
    }
    expression = {"op": "and", "args": [{"literal": True}, invalid]}
    if location == "truth":
        raw["truths"].append({"id": "bad", "expression": expression, "required": False})
    elif location in {"when", "condition"}:
        raw["components"][0]["items"][0][location] = expression
    else:
        raw["rules"] = [
            {
                "id": "bad",
                "when": expression if location == "rule" else {"literal": True},
                "effect": {
                    "type": "subtract_total",
                    "value": expression if location == "deduction" else {"literal": 0},
                },
            }
        ]
    with pytest.raises(AppPackageError, match="contains cannot search for a list"):
        validate(raw)


def test_unknown_single_record_field_is_checked_at_runtime():
    raw = declaration()
    raw["truths"][0]["record"]["reducer"] = "single"
    assert validate(raw)["truths"][0]["record"]["reducer"] == "single"


@pytest.mark.parametrize("operator", ["contains_all", "contains_any"])
def test_undeclared_membership_operators_are_not_alternate_formats(operator):
    raw = declaration()
    raw["components"][0]["items"][0]["condition"]["op"] = operator
    with pytest.raises(AppPackageError, match="op is unsupported"):
        validate(raw)
