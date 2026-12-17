from __future__ import annotations

from pathlib import Path

from scripts.lint_task_instructions import audit_task_instructions

ROOT = Path(__file__).resolve().parents[1]
CURRENT_TASKS = ROOT / "packages/task"


def test_all_maintained_current_instructions_pass_audit_and_compiler():
    from lifeworld.task_package.preflight import check_task

    report = audit_task_instructions(CURRENT_TASKS)
    assert report["ok"] and report["task_count"] == 10
    for row in report["tasks"]:
        assert not check_task(CURRENT_TASKS / row["source"])["issues"]
