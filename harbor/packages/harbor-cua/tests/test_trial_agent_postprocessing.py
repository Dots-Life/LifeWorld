"""Drive Trial's post-run gate with the real CUA/Claude trajectory parser."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from harbor_cua.claude_code import CuaClaudeCode
from harbor_cua.harness_profile import ClaudeHarnessProfile, HarnessToolPolicy

from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.models.agent.context import AgentContext
from harbor.models.task.task import Task
from harbor.models.trial.config import AgentConfig, TaskConfig, TrialConfig
from harbor.models.trial.paths import TrialPaths
from harbor.trial.trial import Trial

PROFILE = ClaudeHarnessProfile(
    profile_id="postprocessing-test",
    cli_version="2.1.210",
    revision_factory=lambda: "test-revision",
    tool_policy=HarnessToolPolicy(None),
    working_directory="/tmp",
)


async def _run_trial(tmp_path: Path, context_values: dict, *, with_session=True):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "task.toml").write_text(
        "[agent]\ntimeout_sec = 10\n[verifier]\ntimeout_sec = 10\n"
        "[environment]\ndocker_image = 'synthetic-image'\n"
    )
    (task_dir / "instruction.md").write_text("Attempt the task.")
    (task_dir / "environment").mkdir()
    (task_dir / "tests").mkdir()
    (task_dir / "tests" / "test.sh").write_text("#!/bin/bash\nexit 0\n")
    config = TrialConfig(
        task=TaskConfig(path=task_dir),
        trial_name="postprocessing-trial",
        trials_dir=tmp_path / "trials",
        agent=AgentConfig(name="claude-code"),
    )
    paths = TrialPaths(config.trials_dir / config.trial_name)
    agent = CuaClaudeCode(
        logs_dir=paths.agent_dir,
        harness_profile_import_path=f"{__name__}:PROFILE",
    )

    async def run_agent(*, instruction, environment, context):
        # Execution/classification is covered separately with the real shell.
        # Here a real installed agent reaches Trial with its early metadata.
        for key, value in context_values.items():
            setattr(context, key, value)
        if with_session:
            session_dir = agent.logs_dir / "sessions" / "projects" / "-app"
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "session.jsonl").write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "sessionId": "postprocessing-test",
                        "version": "2.1.210",
                        "timestamp": "2026-09-09T00:00:00Z",
                        "message": {
                            "id": "message-1",
                            "role": "assistant",
                            "model": "test-model",
                            "content": [{"type": "text", "text": "Attempted answer"}],
                            "usage": {
                                "input_tokens": 101,
                                "cache_read_input_tokens": 13,
                                "output_tokens": 7,
                            },
                        },
                    }
                )
                + "\n"
            )

    agent.run = AsyncMock(side_effect=run_agent)
    agent.presetup = AsyncMock()
    agent.setup = AsyncMock()
    environment = MagicMock(spec=BaseEnvironment)
    environment.is_mounted = True
    environment.supports_separate_verifier = True
    environment.task_instruction = None
    environment.execution_wall_timeout_sec.return_value = None
    environment.execution_termination = AsyncMock(return_value=None)
    environment.execution_health_checks.return_value = ()
    environment.resolve_start_timeout_sec.side_effect = lambda timeout: timeout
    environment.runtime_metadata.return_value = {}
    environment.runtime_capability_catalog.return_value = None
    environment.run_host_verification.return_value = None
    environment.verify.return_value = None

    async def run_test(**kwargs):
        paths.reward_text_path.write_text("0.5")
        return ExecResult(return_code=0)

    environment.run_task_test = AsyncMock(side_effect=run_test)
    with (
        patch(
            "harbor.trial.trial.EnvironmentFactory.create_environment_from_config",
            return_value=environment,
        ),
        patch(
            "harbor.trial.trial.AgentFactory.create_agent_from_config",
            return_value=agent,
        ),
        patch.object(
            agent, "populate_context_post_run", wraps=agent.populate_context_post_run
        ) as parse,
    ):
        trial = Trial(config, _task=Task(task_dir))
        result = await trial.run()
        # Error/finalization paths can reach the gate again; parsing is once-only.
        await trial._maybe_populate_agent_context_async()
        await trial._maybe_populate_agent_context_async()
    return result, paths.agent_dir / "trajectory.json", parse.call_count


@pytest.mark.parametrize(
    "metadata",
    [None, {}, {"custom_label": "kept"}, {"cua_terminal_reason": "max_turns"}],
)
async def test_metadata_only_still_extracts_trajectory_and_usage(tmp_path, metadata):
    result, trajectory_path, calls = await _run_trial(tmp_path, {"metadata": metadata})

    assert result.exception_info is None
    assert result.verifier_result.rewards == {"reward": 0.5}
    assert result.agent_result.metadata == metadata
    assert result.agent_result.n_input_tokens == 114
    assert result.agent_result.n_cache_tokens == 13
    assert result.agent_result.n_output_tokens == 7
    trajectory = json.loads(trajectory_path.read_text())
    assert trajectory["final_metrics"]["total_prompt_tokens"] == 114
    assert trajectory["final_metrics"]["total_completion_tokens"] == 7
    assert calls == 1


@pytest.mark.parametrize(
    "populated",
    [
        {"n_input_tokens": 0, "n_output_tokens": 2},
        {"cost_usd": 0.0},
        {"rollout_details": [{"completion_token_ids": [[1, 2, 3]]}]},
    ],
)
async def test_existing_execution_data_is_not_reparsed_or_overwritten(
    tmp_path, populated
):
    supplied = {"metadata": {"custom_label": "kept"}, **populated}
    result, trajectory_path, calls = await _run_trial(tmp_path, supplied)

    assert result.exception_info is None
    for key, value in supplied.items():
        assert getattr(result.agent_result, key) == value
    assert calls == 0
    assert not trajectory_path.exists()


async def test_empty_parser_result_is_not_repeated_during_finalization(tmp_path):
    result, trajectory_path, calls = await _run_trial(
        tmp_path,
        {"metadata": {"cua_terminal_reason": "max_turns"}},
        with_session=False,
    )
    assert result.exception_info is None
    assert result.agent_result.n_input_tokens is None
    assert not trajectory_path.exists()
    assert calls == 1


def test_context_default_empty_check_still_includes_metadata():
    context = AgentContext(metadata={"cua_terminal_reason": "max_turns"})
    assert not context.is_empty()
    assert context.is_empty(exclude_metadata=True)
