"""A submitted bank digest is compared with complete issued digest entries."""

import pytest

from harbor.environments.lifeworld.record_contract import digest
from harbor.environments.lifeworld.verifier import (
    LifeWorldTaskVerifier,
    evaluate_expression,
)
from tests.unit.environments.test_lifeworld_record_cardinality import inputs


def contains(container, member):
    return evaluate_expression(
        {"op": "contains", "args": [{"truth": "container"}, {"truth": "member"}]},
        {"container": container, "member": member},
    )


@pytest.mark.parametrize(
    "container,member,expected",
    [
        (["sha256:original", "sha256:replacement"], "sha256:replacement", True),
        (["sha256:original"], "sha256:orig", False),
        ([], "sha256:original", False),
        (["original"], "ORIGINAL", False),
        ([None], None, True),
        ([True], 1, False),
        ([1], True, False),
        ([1], 1.0, False),
        ([1.0], 1.0, True),
        (None, "absent", False),
        ("银行出具完整流水", "完整流水", True),
        ("bank statement", "other", False),
    ],
)
def test_exact_scalar_membership_and_text_substring_are_distinct(
    container, member, expected
):
    assert contains(container, member) is expected


@pytest.mark.parametrize(
    "container,member",
    [
        ([{}], "x"),
        ([[]], "x"),
        ([float("nan")], "x"),
        ([], {}),
        ([], []),
        ([], float("inf")),
        ("123", 23),
        (123, "23"),
        ({"x": 1}, "x"),
    ],
)
def test_membership_never_coerces_malformed_operands(container, member):
    with pytest.raises(ValueError, match="contains requires"):
        contains(container, member)


@pytest.mark.parametrize("operator", ["contains_all", "contains_any"])
def test_runtime_does_not_accept_undeclared_collection_operators(operator):
    with pytest.raises(ValueError, match="unsupported expression operator"):
        evaluate_expression(
            {"op": operator, "args": [{"literal": None}, {"literal": "x"}]}, {}
        )


@pytest.mark.parametrize(
    "issued", [["sha256:older", "sha256:submitted"], [], ["sha256:submitted-extra"]]
)
def test_statement_rule_scores_lists_without_a_cardinality_shortcut(tmp_path, issued):
    evaluation, evidence = inputs(1)
    selector = {
        **evaluation["truths"][1]["record"],
        "field": "digest",
        "reducer": "list",
    }
    evaluation["truths"] = [
        {"id": name, "record": {**selector, "where": {"kind": name}}, "required": False}
        for name in (
            "bank_digest",
            "statement_original_digest",
            "statement_stored_digest",
        )
    ]
    # The submitted digest is scalar; the three authoritative collections may
    # contain multiple issuances or none, exactly as the original task permits.
    condition = {
        "op": "and",
        "args": [
            {
                "op": "contains",
                "args": [{"truth": row["id"]}, {"literal": "sha256:submitted"}],
            }
            for row in evaluation["truths"]
        ],
    }
    evaluation["components"][0]["items"][0]["condition"] = condition
    evidence["record_truths"]["values"] = {
        row["id"]: {
            "value": issued,
            "selector_digest": digest(row["record"]),
            "provenance": {},
        }
        for row in evaluation["truths"]
    }
    rewards, card = LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "delivery.jsonl",
    ).evaluate()
    assert card["status"] == "SCORED" and card["valid"], card["failures"]
    assert rewards["reward"] == (1 if "sha256:submitted" in issued else 0)
