"""Teardown must retire inference before requesting a stable World snapshot."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment


def environment():
    value = object.__new__(LifeWorldCuaEnvironment)
    value._participant_services = [{"scope": "fixture"}]
    value._native_carrier = SimpleNamespace(close=AsyncMock())
    value._host_carrier = SimpleNamespace(stop=AsyncMock())
    value._engine = SimpleNamespace(stop=AsyncMock())
    value._stop_desktop_recording = AsyncMock()
    value._artifacts_collected = False
    return value


@pytest.mark.asyncio
async def test_snapshot_can_finish_when_an_actor_owns_the_world_gate(monkeypatch):
    env = environment()
    actor_retired = asyncio.Event()
    evidence = {"world_snapshot": "terminal-cut"}
    env._evidence_high_water = evidence

    async def close(services):
        assert services == env._participant_services
        actor_retired.set()

    async def collect(*, strict):
        assert strict is False
        await actor_retired.wait()

    env._collect_engine_artifacts = AsyncMock(side_effect=collect)
    monkeypatch.setattr(
        "harbor.environments.lifeworld.model_gateway.close_participant_services",
        close,
    )
    await asyncio.wait_for(env.stop(delete=True), timeout=1)

    env._collect_engine_artifacts.assert_awaited_once_with(strict=False)
    env._native_carrier.close.assert_awaited_once()
    env._host_carrier.stop.assert_awaited_once_with(True)
    env._engine.stop.assert_awaited_once_with(delete=True)
    assert env._evidence_high_water is evidence


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["participant", "snapshot", "native", "carrier"])
async def test_cleanup_fault_does_not_skip_remaining_owners(monkeypatch, failure):
    env = environment()
    env._collect_engine_artifacts = AsyncMock()
    close = AsyncMock()
    monkeypatch.setattr(
        "harbor.environments.lifeworld.model_gateway.close_participant_services",
        close,
    )
    {
        "participant": close,
        "snapshot": env._collect_engine_artifacts,
        "native": env._native_carrier.close,
        "carrier": env._host_carrier.stop,
    }[failure].side_effect = RuntimeError(failure)

    with pytest.raises(RuntimeError, match=failure):
        await env.stop(delete=True)

    close.assert_awaited_once_with(env._participant_services)
    env._collect_engine_artifacts.assert_awaited_once_with(strict=False)
    env._native_carrier.close.assert_awaited_once()
    env._host_carrier.stop.assert_awaited_once_with(True)
    env._engine.stop.assert_awaited_once_with(delete=True)


@pytest.mark.asyncio
async def test_actor_close_failure_preserves_post_agent_diagnostics_and_recording(monkeypatch):
    env = environment()
    env._audit_native_schedule_time = AsyncMock()
    capture = AsyncMock(return_value={"epoch_ns": 100, "now_ns": 20})
    monkeypatch.setattr(
        "harbor.environments.lifeworld.setup_diagnostics.capture_runtime_terminal", capture
    )
    monkeypatch.setattr(
        "harbor.environments.lifeworld.model_gateway.close_participant_services",
        AsyncMock(side_effect=TimeoutError("participant close failed")),
    )
    with pytest.raises(TimeoutError, match="participant close failed"):
        await env.after_agent_execution()
    capture.assert_awaited_once_with(env)
    env._audit_native_schedule_time.assert_awaited_once_with(120, final=True)
    env._stop_desktop_recording.assert_awaited_once()
