"""Human rubric input sharing the task verifier's aggregation and score contract."""

from __future__ import annotations

import asyncio
import json
import math
from copy import deepcopy
from pathlib import Path
from datetime import UTC, datetime, timedelta

from harbor.environments.lifeworld.evaluation_schema import validate_evaluation
from harbor.environments.lifeworld.verifier import (
    LifeWorldTaskVerifier,
    current_verifier_truth_catalog,
)
from harbor.models.verifier.result import VerifierResult


def rubric_rows(evaluation):
    rows = []
    for component in evaluation["components"]:
        for item in component["items"]:
            criteria = item.get("rubric") or [
                {
                    "id": "",
                    "description": item.get("description", ""),
                    "max_points": item["points"],
                }
            ]
            for criterion in criteria:
                rows.append(
                    {
                        "id": "/".join(
                            filter(None, [component["id"], item["id"], criterion["id"]])
                        ),
                        "component": component["id"],
                        "item": item["id"],
                        "description": item.get("description", "")
                        + (
                            " · " + criterion.get("instruction", "")
                            if criterion["id"]
                            else ""
                        ),
                        "maximum": criterion["max_points"],
                        "method": item["method"],
                        "credit": item.get("credit", "achievement"),
                        "when": item["when"],
                        "condition": item.get("condition"),
                    }
                )
    return rows


def evaluate_human(task_id, evaluation, form, *, author):
    rows = rubric_rows(evaluation)
    if (
        set(form) != {"scores", "rules"}
        or set(form["scores"]) != {r["id"] for r in rows}
        or set(form["rules"]) != {r["id"] for r in evaluation["rules"]}
    ):
        raise ValueError("必须填写全部评分项和判定规则，不可增加未定义项目")
    for row in rows:
        entry = form["scores"][row["id"]]
        if not isinstance(entry, dict) or set(entry) != {"score", "reason"}:
            raise ValueError("评分项必须包含分数与依据")
        score = entry["score"]
        if (
            type(score) not in (int, float)
            or not math.isfinite(score)
            or not 0 <= score <= row["maximum"]
        ):
            raise ValueError("评分超出任务定义的范围")
        if row["method"] == "binary" and score not in {0, row["maximum"]}:
            raise ValueError("二元评分项只能填写零分或满分")
        if (
            not isinstance(entry["reason"], str)
            or not entry["reason"].strip()
            or len(entry["reason"]) > 8000
        ):
            raise ValueError("请填写每项的验收依据")
    evaluated_rules = []
    for rule in evaluation["rules"]:
        entry = form["rules"][rule["id"]]
        if (
            not isinstance(entry, dict)
            or set(entry) != {"triggered", "reason"}
            or type(entry["triggered"]) is not bool
            or not isinstance(entry["reason"], str)
            or not entry["reason"].strip()
            or len(entry["reason"]) > 8000
        ):
            raise ValueError("请逐项判定规则是否触发并填写依据")
        evaluated_rules.append((rule, entry["triggered"]))
    components = {}
    for component in evaluation["components"]:
        items = []
        for item in component["items"]:
            entries = [
                form["scores"][r["id"]]
                for r in rows
                if r["component"] == component["id"] and r["item"] == item["id"]
            ]
            items.append(
                {
                    "id": item["id"],
                    "method": "human",
                    "credit": item.get("credit", "achievement"),
                    "description": item.get("description", ""),
                    "points_possible": item["points"],
                    "points_awarded": sum(r["score"] for r in entries),
                    "criteria": deepcopy(entries),
                }
            )
        components[component["id"]] = {
            "maximum": component["maximum"],
            "description": component.get("description", ""),
            "items": items,
            "score": sum(r["points_awarded"] for r in items),
        }
    scorer = LifeWorldTaskVerifier(
        task_id=task_id,
        evaluation=evaluation,
        evidence={},
        agent_dir=Path("."),
        native_input_path=Path("native-user-delivery.jsonl"),
    )
    rewards, card = scorer.aggregate(
        components,
        evaluated_rules=evaluated_rules,
        failures=[],
        truth_details=[],
        truths={},
        judge_audit=[],
    )
    card.update(
        evaluation_mode="human",
        human_evaluation={
            "author": author,
            "submitted_at": datetime.now(UTC).isoformat(),
            "form": deepcopy(form),
        },
    )
    return VerifierResult(
        rewards=rewards,
        score_breakdown=card,
        status=card["status"],
        failures=card["failures"],
    )


class HumanEvaluation:
    def __init__(self, trial):
        self.trial = trial
        self.ready = False
        self.session = None
        self.future = None
        self.revision = 0
        self.form = {"scores": {}, "rules": {}}
        self.result = None
        declaration = json.loads(
            (trial._task.paths.task_dir / "verifier/task.json").read_text()
        )
        self.task_id = declaration["task_id"]
        self.evaluation = validate_evaluation(
            declaration["evaluation"]["evaluation"],
            catalog=current_verifier_truth_catalog(),
        )

    def view(self):
        return {
            "deadline_at": getattr(self, "deadline_at", None),
            "ready": self.ready,
            "submitted": self.result is not None,
            "revision": self.revision,
            "form": self.form,
            "rows": rubric_rows(self.evaluation),
            "rules": self.evaluation["rules"],
        }

    def submit(self, *, revision, form, author):
        if revision != self.revision:
            raise ValueError("评分表已更新，请刷新页面")
        if not self.ready or self.future is None or self.future.done():
            raise ValueError("当前不在人工验收阶段")
        result = evaluate_human(self.task_id, self.evaluation, form, author=author)
        from harbor.environments.lifeworld.environment import _atomic_write_json

        root = self.trial._trial_paths
        _atomic_write_json(
            root.trial_dir / "human-evaluation.json",
            result.score_breakdown["human_evaluation"],
        )
        _atomic_write_json(root.reward_json_path, result.rewards)
        _atomic_write_json(root.score_breakdown_path, result.score_breakdown)
        self.form = deepcopy(form)
        self.revision += 1
        self.result = result
        self.future.set_result(result)
        self.ready = False
        return self.view()

    async def run(self):
        from harbor.manual.session import ManualSession

        trial, environment = self.trial, self.trial._environment
        await environment.freeze_evidence_high_water()
        await environment.begin_human_inspection()
        config = trial.config.interaction.model_copy(deep=True)
        config.timeout_sec = config.human_review_timeout_sec
        root = trial._trial_paths.trial_dir / "human-inspection"
        self.session = ManualSession(
            cua=environment.cua,
            environment=environment,
            shell_user=trial._task.config.agent.user,
            agent_dir=root / "actions",
            session_dir=root,
            session_id=trial.config.trial_name + "-inspection",
            instruction=trial._task.instruction,
            config=config,
            logger=trial._logger,
        )
        self.future = asyncio.get_running_loop().create_future()
        self.deadline_at = (
            datetime.now(UTC) + timedelta(seconds=config.human_review_timeout_sec)
        ).isoformat()
        self.ready = True
        try:
            return await self.future
        finally:
            self.ready = False
            await self.session.mark_complete()
            self.session._writer.close()
