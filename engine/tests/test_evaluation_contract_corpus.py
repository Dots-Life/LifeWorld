from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.verifier.truth_catalog import current_verifier_truth_catalog
from lifeworld.task_package.evaluation_schema import (
    EVALUATION_ERROR_CATEGORIES,
    EVALUATION_SCHEMA_ID,
    evaluation_error_category,
    validate_evaluation,
)


ROOT = Path(__file__).resolve().parents[1]
CORPUS_PATH = ROOT / "contracts" / "lifeworld" / "verifier-evaluation" / "corpus.json"


def _load_cases() -> list[dict[str, Any]]:
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    assert set(corpus) == {"contract", "error_categories", "cases"}
    assert corpus["contract"] == EVALUATION_SCHEMA_ID
    assert set(corpus["error_categories"]) == EVALUATION_ERROR_CATEGORIES
    assert isinstance(corpus["cases"], list) and corpus["cases"]

    case_ids: set[str] = set()
    valid_results: set[bool] = set()
    for case in corpus["cases"]:
        assert set(case) == {"id", "task_id", "evaluation", "expected"}
        assert isinstance(case["id"], str) and case["id"]
        assert case["id"] not in case_ids
        case_ids.add(case["id"])
        assert isinstance(case["task_id"], str) and case["task_id"]

        expected = case["expected"]
        assert isinstance(expected, dict)
        assert isinstance(expected.get("valid"), bool)
        valid_results.add(expected["valid"])
        if expected["valid"]:
            assert set(expected) == {"valid", "canonical"}
            assert isinstance(expected["canonical"], dict)
        else:
            assert set(expected) == {
                "valid",
                "error_category",
                "error_message",
            }
            assert expected["error_category"] in EVALUATION_ERROR_CATEGORIES
            assert isinstance(expected["error_message"], str)

    assert valid_results == {False, True}
    return corpus["cases"]


CASES = _load_cases()


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_world_producer_matches_evaluation_contract_corpus(case: dict[str, Any]):
    expected = case["expected"]
    if expected["valid"]:
        canonical = validate_evaluation(
            case["evaluation"],
            catalog=current_verifier_truth_catalog(),
        )
        assert json.dumps(
            canonical,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
        ) == json.dumps(
            expected["canonical"],
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
        )
        return

    with pytest.raises(AppPackageError) as raised:
        validate_evaluation(
            case["evaluation"],
            catalog=current_verifier_truth_catalog(),
        )
    assert evaluation_error_category(raised.value) == expected["error_category"]
    assert str(raised.value) == expected["error_message"]
