from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.lint_task_instructions import (
    TaskInstructionAuditError,
    audit_task_instructions,
)


def _write_minimal_task(
    root: Path,
    *,
    task_id: str,
    instruction: str,
    instruction_ref: str = "instruction.md",
) -> None:
    root.mkdir(parents=True)
    (root / "task.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.task-package",
                "projection": "authoring",
                "task_id": task_id,
                "release_id": task_id + "-v0.0",
                "version": "0.0",
                "instruction": instruction_ref,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / instruction_ref).write_text(instruction, encoding="utf-8")


def test_task_instruction_audit_reports_every_current_source(tmp_path):
    _write_minimal_task(
        tmp_path / "natural",
        task_id="natural",
        instruction="请安排父亲的上门照护，并把实际费用告诉我。",
    )
    _write_minimal_task(
        tmp_path / "scaffolded",
        task_id="scaffolded",
        instruction="在终端使用 sleep 2h；处理完成前不要结束任务。",
    )

    report = audit_task_instructions(tmp_path)

    assert report["schema_id"] == "lifeworld.task-authoring-quality"
    assert report["task_count"] == 2
    assert report["issue_count"] == 2
    assert not report["ok"]
    assert report["tasks"][0]["ok"]
    assert [issue["code"] for issue in report["tasks"][1]["issues"]] == [
        "artificial_wait",
        "task_termination",
    ]


def test_task_instruction_audit_fails_closed_on_escaping_source(tmp_path):
    package = tmp_path / "escaping"
    package.mkdir()
    (package / "task.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.task-package",
                "projection": "authoring",
                "task_id": "escaping",
                "release_id": "escaping-v0.0",
                "version": "0.0",
                "instruction": "../answer.md",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "answer.md").write_text("隐藏内容", encoding="utf-8")

    with pytest.raises(TaskInstructionAuditError, match="safe relative path"):
        audit_task_instructions(tmp_path)


def test_task_instruction_audit_rejects_instruction_symlink(tmp_path):
    package = tmp_path / "symlinked"
    _write_minimal_task(package, task_id="symlinked", instruction="现实目标")
    instruction = package / "instruction.md"
    instruction.unlink()
    target = tmp_path / "shared-instruction.md"
    target.write_text("现实目标", encoding="utf-8")
    instruction.symlink_to(target)

    with pytest.raises(TaskInstructionAuditError, match="unavailable inside"):
        audit_task_instructions(tmp_path)


def test_task_instruction_audit_requires_path_without_coercion():
    with pytest.raises(TypeError, match="pathlib.Path"):
        audit_task_instructions("packages/task")  # type: ignore[arg-type]
