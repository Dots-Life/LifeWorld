"""v3.6 I-11: verifier evidence is frozen at the native terminal."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from harbor.agents.lifeworld.adapters import (
    LifeWorldCodex,
    LifeWorldOpenCode,
    LifeWorldOpenHands,
)
from harbor.agents.lifeworld.claude import LifeWorldClaude
from harbor.agents.lifeworld.extended import LifeWorldDSH, LifeWorldOpenClaw
from harbor.agents.lifeworld.terminal_evidence import TerminalEvidenceMixin
from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment


@pytest.mark.parametrize(
    "agent",
    [
        LifeWorldClaude,
        LifeWorldCodex,
        LifeWorldOpenCode,
        LifeWorldOpenHands,
        LifeWorldOpenClaw,
        LifeWorldDSH,
    ],
)
def test_every_lifeworld_harness_exposes_the_terminal_observer(agent):
    assert issubclass(agent, TerminalEvidenceMixin)
    assert callable(getattr(agent, "bind_live_terminal_observer"))


class _Agent(TerminalEvidenceMixin):
    pass


async def test_terminal_signal_runs_both_stages_once():
    stages: list[str] = []

    async def observer(stage):
        stages.append(stage)

    agent = _Agent()
    agent.bind_live_terminal_observer(observer)
    assert await agent.signal_native_terminal() is True
    assert await agent.signal_native_terminal() is False  # duplicate ignored
    assert stages == ["terminal_observed", "evidence_high_water"]


async def test_no_observer_is_a_no_op():
    assert await _Agent().signal_native_terminal() is False


async def test_cancelled_signal_is_not_replayed():
    stages: list[str] = []

    async def observer(stage):
        stages.append(stage)
        if stage == "terminal_observed":
            raise asyncio.CancelledError

    agent = _Agent()
    agent.bind_live_terminal_observer(observer)
    with pytest.raises(asyncio.CancelledError):
        await agent.signal_native_terminal()
    assert await agent.signal_native_terminal() is False
    assert stages == ["terminal_observed"]


class _World:
    """Engine artifact collection returning the current World revision."""

    def __init__(self, tmp_path: Path):
        self.revision = 0
        self.tmp_path = tmp_path

    async def collect(self, *, strict):
        path = self.tmp_path / f"world-{self.revision}.json"
        path.write_text(str(self.revision))
        return {"world": path}


def _environment(world: _World, scored: list):
    env = object.__new__(LifeWorldCuaEnvironment)
    env._evidence_high_water = None

    async def no_files():
        return None

    async def score(*, task, trial_paths, snapshots, override_env):
        scored.append(snapshots["world"].read_text())
        return {"reward": 1.0}, {"schema_id": "lifeworld.scorecard", "status": "SCORED"}

    env._freeze_file_artifacts = no_files
    env._collect_engine_artifacts = world.collect
    env._score = score
    return env


class _Paths:
    def __init__(self, root: Path):
        self.reward_json_path = root / "reward.json"
        self.score_breakdown_path = root / "score-breakdown.json"


async def test_world_change_after_agent_terminal_is_excluded(tmp_path):
    import json

    world, scored = _World(tmp_path), []
    env = _environment(world, scored)
    await env.freeze_evidence_high_water()  # agent terminal
    world.revision = 1  # an Actor acts after the agent finished
    result = await env.verify(task=None, trial_paths=_Paths(tmp_path))
    assert scored == ["0"]
    card = json.loads((tmp_path / "score-breakdown.json").read_text())
    assert card["evidence_frozen_at_agent_end"] is True
    assert result.score_breakdown["evidence_frozen_at_agent_end"] is True
    # A second freeze never replaces the first cut.
    await env.freeze_evidence_high_water()
    assert env._evidence_high_water["world"].read_text() == "0"


async def test_without_terminal_signal_verify_time_cut_is_labelled(tmp_path):
    import json

    world, scored = _World(tmp_path), []
    env = _environment(world, scored)
    world.revision = 2
    await env.verify(task=None, trial_paths=_Paths(tmp_path))
    assert scored == ["2"]
    card = json.loads((tmp_path / "score-breakdown.json").read_text())
    assert card["evidence_frozen_at_agent_end"] is False
