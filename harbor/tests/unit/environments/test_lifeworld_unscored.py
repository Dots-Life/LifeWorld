"""Explicit rollout-only tasks retain failures and never publish synthetic scores."""

import json
from types import SimpleNamespace

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.models.trial.outcome import TrialStatus, WorldEngineFaultError
from harbor.models.verifier.result import VerifierResult
from harbor.models.job.result import SCORED_STATS_EXCLUDED_STATUSES
from harbor.trial.trial import Trial


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [False, True])
async def test_unscored_finishes_without_reward_but_keeps_runtime_faults(
    tmp_path, fault
):
    verifier = tmp_path / "verifier"
    verifier.mkdir()
    (verifier / "task.json").write_text(
        json.dumps({"task_id": "creative", "evaluation": {"mode": "none"}})
    )
    evidence = tmp_path / "evidence.json"
    evidence.write_text("{}")
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._judge_model_service = None  # set by __init__; no judge bound
    rewards, scorecard = await environment._score(
        task=SimpleNamespace(paths=SimpleNamespace(task_dir=tmp_path)),
        trial_paths=None,
        snapshots={"evidence": evidence},
        override_env=None,
    )
    result = VerifierResult(
        rewards=rewards, status=scorecard["status"], score_breakdown=scorecard
    )
    trial = object.__new__(Trial)
    trial._result = SimpleNamespace(
        verifier_result=result,
        failures=[WorldEngineFaultError("disconnected").failure] if fault else [],
    )
    trial._trial_paths = SimpleNamespace(score_breakdown_path=tmp_path / "score.json")
    trial._publish_complete_scorecard_outcome()
    assert result.rewards is None
    assert result.status == (
        TrialStatus.WORLD_ENGINE_FAULTED if fault else TrialStatus.UNSCORED
    )
    assert result.score_breakdown["task_success"] is None
    assert result.score_breakdown["aggregation"]["reward_published"] is False
    assert result.status in SCORED_STATS_EXCLUDED_STATUSES
    assert bool(result.failures) == fault


@pytest.mark.asyncio
async def test_malformed_opt_out_cannot_bypass_evaluation(tmp_path):
    verifier = tmp_path / "verifier"
    verifier.mkdir()
    (verifier / "task.json").write_text(
        json.dumps(
            {"task_id": "creative", "evaluation": {"mode": "none", "evaluation": {}}}
        )
    )
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._judge_model_service = None  # set by __init__; no judge bound
    with pytest.raises(ValueError, match="Invalid explicit"):
        await environment._score(
            task=SimpleNamespace(paths=SimpleNamespace(task_dir=tmp_path)),
            trial_paths=None,
            snapshots={"evidence": tmp_path / "evidence.json"},
            override_env=None,
        )
