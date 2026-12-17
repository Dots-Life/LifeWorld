"""Coverage is bound to author declarations; missing links remain visible."""

from pathlib import Path
import json

import pytest

from lifeworld.authoring.task_report import evaluation_coverage, task_report
from scripts.content_author import verification_catalog

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "name, count",
    [
        ("living-calendar-reconcile-real-client", 10),
        ("living-dining-change-real-client", 12),
        ("living-visa-material-correction-real-client", 8),
    ],
)
def test_first_three_tasks_link_requirements_to_current_evidence(name, count):
    report = task_report(ROOT / "packages/task" / name)
    coverage = report["coverage"]
    assert len(coverage["checks"]) == count
    assert not coverage["unmapped_requirements"]
    for check in coverage["checks"].values():
        assert check["evidence"]
    assert len(coverage["success_criteria"]["success_items"]) == count


def test_unlinked_or_misspelled_requirement_is_never_called_covered():
    root = ROOT / "packages/task/living-calendar-reconcile-real-client"
    task = json.loads((root / "task.json").read_text())
    evaluation = json.loads((root / task["verifier"]["evaluation"]).read_text())
    assert len(evaluation_coverage(task, evaluation)["unmapped_requirements"]) == 5
    with pytest.raises(ValueError, match="unknown checks"):
        evaluation_coverage(
            task, evaluation, {"keep_dental": ["requested_work.misspelled"]}
        )


def test_catalog_reuses_world_owned_truths_and_expression_operators():
    catalog = verification_catalog()
    assert catalog["truths"]["truths"]
    assert "and" in catalog["expression_operators"]
    assert catalog["evaluation_modes"] == ["formal", "none"]
