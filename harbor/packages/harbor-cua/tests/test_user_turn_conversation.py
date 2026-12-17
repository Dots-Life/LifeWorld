"""Common natural user loop, independent of any benchmark's task truth."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json

import pytest

from harbor.agents.installed.claude_code import ClaudeCode
from harbor.models.agent.context import AgentContext
from harbor_cua.claude_code import CuaClaudeCode
from harbor_cua.harness_profile import ClaudeHarnessProfile, HarnessToolPolicy
from harbor_cua.user_interaction import current_user_request_id

PROFILE = ClaudeHarnessProfile(
    profile_id="ordinary-natural-cua",
    cli_version="2.1.76",
    revision_factory=lambda: "test-revision",
    tool_policy=HarnessToolPolicy(None),
    natural_user_turns=True,
)


class Environment:
    def __init__(self):
        self.answers = iter(["Use my travel account.", None])
        self.invocations = []
        self.questions = []
        self.requests = []
        self.session = "164b2c06-0775-4c8f-90fa-935473294806"
        self.result = None

    def user_simulator_enabled(self):
        return True

    async def agent_turn_terminated(self):
        return False

    async def resolve_user_turn(self, question):
        self.questions.append(question)
        self.requests.append(current_user_request_id())
        return next(self.answers)

    async def exec(self, command, **kwargs):
        return SimpleNamespace(return_code=0, stdout="", stderr="")

    async def download_file(self, source_path, target_path):
        Path(target_path).write_text(json.dumps(self.result))


@pytest.mark.asyncio
async def test_legal_user_turn_resumes_native_session_then_true_episode_end(
    tmp_path, monkeypatch
):
    environment = Environment()
    agent = CuaClaudeCode(
        logs_dir=tmp_path,
        model_name="test-model",
        harness_profile_import_path=__name__ + ":PROFILE",
    )

    async def native_run(self, instruction, env, context):
        env.invocations.append((instruction, self._resolved_flags.get("resume")))
        env.result = {
            "type": "result",
            "subtype": "success",
            "session_id": env.session,
            "result": "Which account?"
            if len(env.invocations) == 1
            else "The account is selected.",
        }

    monkeypatch.setattr(ClaudeCode, "run", native_run)
    monkeypatch.setattr(agent, "_archive_user_turn_log", AsyncMock())
    await agent._run_agent_conversation(
        "Help with my application", environment, AgentContext(), phase_number=1
    )
    assert environment.invocations == [
        ("Help with my application", None),
        ("Use my travel account.", environment.session),
    ]
    assert environment.questions == ["Which account?", "The account is selected."]
    assert len(set(environment.requests)) == 2
    assert "resume" not in agent._resolved_flags
    assert agent._archive_user_turn_log.await_count == 1
    with pytest.raises(RuntimeError, match="without a native request"):
        current_user_request_id()


@pytest.mark.asyncio
async def test_native_budget_stop_is_terminal_and_never_invents_a_user_answer(
    tmp_path, monkeypatch
):
    environment = Environment()
    agent = CuaClaudeCode(
        logs_dir=tmp_path,
        model_name="test-model",
        harness_profile_import_path=__name__ + ":PROFILE",
    )

    async def native_run(self, instruction, env, context):
        env.result = {
            "type": "result",
            "subtype": "error_max_turns",
            "session_id": env.session,
            "result": "turn limit",
        }

    monkeypatch.setattr(ClaudeCode, "run", native_run)
    await agent._run_agent_conversation(
        "Help", environment, AgentContext(), phase_number=1
    )
    assert environment.questions == []
