import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.environments import health
from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.models.trial.outcome import ClassifiedTrialError, WorldEngineFaultError


async def test_completed_operation_cannot_hang_on_uncancellable_health_monitor():
    started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    unjoined = []

    async def monitor():
        started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()

    async def operation():
        await started.wait()
        return "post-agent hook complete"

    try:
        with pytest.raises(ClassifiedTrialError) as error:
            await asyncio.wait_for(
                health.run_with_health_checks(
                    operation(),
                    checks=(monitor,),
                    on_unjoined=unjoined.append,
                    shutdown_timeout_sec=0.01,
                ),
                timeout=1,
            )
        assert error.value.failure.code == "execution_health_shutdown_timeout"
        assert monitor.__qualname__ in error.value.failure.message
        assert cancelled.is_set() and len(unjoined) == 1
        assert not unjoined[0].done()
    finally:
        release.set()
        await asyncio.sleep(0)
        for task in unjoined:
            task.cancel()
        await asyncio.gather(*unjoined, return_exceptions=True)


async def test_health_shutdown_preserves_the_original_world_failure():
    ready, release = asyncio.Event(), asyncio.Event()
    unjoined = []

    async def check():
        ready.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass

    async def operation():
        await ready.wait()
        raise WorldEngineFaultError("owner rejected request", code="owner_failure")

    try:
        with pytest.raises(WorldEngineFaultError) as error:
            await health.run_with_health_checks(
                operation(),
                checks=(check,),
                shutdown_timeout_sec=0.01,
                on_unjoined=unjoined.append,
            )
        assert error.value.failure.code == "owner_failure"
        assert "cancellation deadline" in error.value.__notes__[0]
    finally:
        release.set()
        await asyncio.sleep(0)
        for task in unjoined:
            task.cancel()
        await asyncio.gather(*unjoined, return_exceptions=True)


async def test_clock_observation_reuses_health_response_without_new_rpc(
    tmp_path, monkeypatch
):
    import json
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from harbor.utils import evidence_executor
    from harbor.environments.lifeworld import environment as environment_module

    def forbidden_telemetry_fsync(_descriptor):
        raise AssertionError(
            "UI clock snapshots must not wait for durable evidence flush"
        )

    monkeypatch.setattr(environment_module.os, "fsync", forbidden_telemetry_fsync)
    env = environment(healthy_payload())
    env.session_id = "trial-one"
    env.trial_paths = SimpleNamespace(trial_dir=tmp_path, agent_dir=tmp_path / "agent")
    epoch = 1_790_000_000_000_000_000
    native = {
        "state": "ready",
        "run_id": "run-one",
        "epoch_ns": epoch,
        "now_ns": 123_000_000_000,
        "handoff": {
            "world_initial_input_ns": epoch + 3_000_000_000,
            "initial_input_receipt": 12,
        },
    }
    env._native = SimpleNamespace(status=AsyncMock(return_value=native))
    env._host_carrier = None
    # Large observations from another Trial must not delay this health sample.
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as blocked_observations:
        monkeypatch.setattr(evidence_executor, "_observations", blocked_observations)
        blocked_observations.submit(release.wait)
        check = asyncio.create_task(env._require_native_runtime())
        try:
            done, _ = await asyncio.wait({check}, timeout=3)
            assert done, "clock publication waited behind bulk observations"
            check.result()
        finally:
            release.set()
            await asyncio.gather(check, return_exceptions=True)
    assert env._native.status.await_count == 1
    clock = json.loads((tmp_path / "world-clock.json").read_text())
    assert clock["trial"] == "trial-one"
    assert clock["world_time_ns"] == epoch + 123_000_000_000
    assert clock["initial_input_receipt"] == 12


def environment(payload):
    result = LifeWorldCuaEnvironment.__new__(LifeWorldCuaEnvironment)
    result._gui_apps = ()
    result._engine = SimpleNamespace(request_privileged=AsyncMock(return_value=payload))
    result.logger = logging.getLogger("test.world-health")
    return result


def unavailable():
    error = WorldEngineFaultError("privileged exec completion marker timed out")
    error.__cause__ = TimeoutError("completion marker was not received")
    return error


def healthy_payload():
    return {
        "components": {"failure_count": 0, "active_count": 0, "failures": []},
        "ok": True,
        "incident": None,
        "actors": None,
    }


async def test_transient_health_transport_timeout_requires_an_actual_fresh_response():
    env = environment(healthy_payload())
    env._engine.request_privileged.side_effect = [unavailable(), healthy_payload()]
    await env._require_world_runtime()
    assert env._engine.request_privileged.await_count == 2
    assert all(
        call.args == ("GET", "/runtime-health")
        for call in env._engine.request_privileged.await_args_list
    )


async def test_persistent_health_transport_timeout_fails_after_bounded_observations():
    env = environment(healthy_payload())
    env._engine.request_privileged.side_effect = unavailable()
    await env._require_world_runtime()
    assert env._engine.request_privileged.await_count == 12


async def test_real_world_failure_after_transient_transport_is_not_retried():
    payload = healthy_payload()
    payload.update(
        ok=False,
        incident={
            "incident_id": "incident-sticky",
            "code": "persistence_failure",
            "phase": "world_state_save",
            "message": "storage failed",
        },
    )
    env = environment(payload)
    env._engine.request_privileged.side_effect = [
        unavailable(),
        payload,
        healthy_payload(),
    ]
    with pytest.raises(WorldEngineFaultError) as raised:
        await env._require_world_runtime()
    assert raised.value.failure.code == "world_runtime_faulted"
    assert env._engine.request_privileged.await_count == 2


async def test_healthy_world_is_checked_over_the_private_control_channel():
    env = environment(
        {
            "components": {"failure_count": 0, "active_count": 0, "failures": []},
            "ok": True,
            "incident": None,
            "actors": None,
        }
    )
    await env.execution_health_checks()[0]()
    env._engine.request_privileged.assert_awaited_once_with(
        "GET", "/runtime-health", timeout_sec=15
    )


async def test_sticky_world_failure_cancels_execution_without_waiting_for_agent_tools():
    env = environment(
        {
            "components": {"failure_count": 0, "active_count": 0, "failures": []},
            "ok": False,
            "actors": None,
            "incident": {
                "incident_id": "incident-000000",
                "code": "persistence_failure",
                "phase": "world_state_save",
                "message": "head=2810, record=2809",
            },
        }
    )
    stopped = asyncio.Event()

    async def operation():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(WorldEngineFaultError) as raised:
        await health.run_with_health_checks(
            operation(), checks=env.execution_health_checks()
        )
    assert stopped.is_set()
    assert raised.value.failure.code == "world_runtime_faulted"
    assert raised.value.failure.retryable is False
    assert "incident-000000" in str(raised.value)


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": True},
        {
            "components": {"failure_count": 0, "active_count": 0, "failures": []},
            "ok": 1,
            "incident": None,
            "actors": None,
        },
        {
            "components": {"failure_count": 0, "active_count": 0, "failures": []},
            "ok": False,
            "incident": None,
            "actors": None,
        },
        {
            "components": {"failure_count": 0, "active_count": 0, "failures": []},
            "ok": True,
            "incident": {},
            "actors": None,
        },
        {
            "components": {"failure_count": 0, "active_count": 0, "failures": []},
            "ok": False,
            "incident": {"message": "failed"},
            "actors": None,
        },
    ],
)
async def test_malformed_health_does_not_silently_continue(payload):
    with pytest.raises(WorldEngineFaultError, match="health response") as raised:
        await environment(payload)._require_world_runtime()
    assert raised.value.failure.code == "world_runtime_health_invalid"


@pytest.mark.parametrize("model_count", [0, 1])
async def test_actor_fault_interrupts_a_tool_held_wait(model_count):
    env = environment(
        {
            "components": {"failure_count": 0, "active_count": 0, "failures": []},
            "ok": False,
            "incident": None,
            "actors": {
                "failure_count": 1,
                "model_service_failure_count": model_count,
                "failures": [],
            },
        }
    )
    stopped = asyncio.Event()

    async def waiting_tool():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(ClassifiedTrialError) as raised:
        await health.run_with_health_checks(
            waiting_tool(), checks=env.execution_health_checks()
        )
    assert stopped.is_set()
    assert raised.value.failure.status == (
        "MODEL_SERVICE_FAULTED" if model_count else "WORLD_ENGINE_FAULTED"
    )


async def test_concurrent_actor_faults_keep_both_owners():
    env = environment(
        {
            "components": {"failure_count": 0, "active_count": 0, "failures": []},
            "ok": False,
            "incident": None,
            "actors": {
                "failure_count": 2,
                "model_service_failure_count": 1,
                "failures": [],
            },
        }
    )
    with pytest.raises(ExceptionGroup) as raised:
        await env._require_world_runtime()
    assert {error.failure.owner for error in raised.value.exceptions} == {
        "world_engine",
        "model_service",
    }


async def test_slow_other_service_does_not_hide_a_world_failure():
    stopped = asyncio.Event()
    slow_started = asyncio.Event()

    async def operation():
        await asyncio.Event().wait()

    async def slow_check():
        slow_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def failed_check():
        await slow_started.wait()
        raise WorldEngineFaultError("world stopped")

    with pytest.raises(WorldEngineFaultError, match="world stopped"):
        await health.run_with_health_checks(
            operation(), checks=(slow_check, failed_check)
        )
    assert stopped.is_set()


async def test_optional_recorder_failure_never_invalidates_healthy_runtime():
    env = environment(healthy_payload())
    env._gui_apps = (object(),)
    env._native = SimpleNamespace(
        status=AsyncMock(
            return_value={
                "state": "ready",
                "desktop_failure": {"command": "screenshot", "message": "X11 deadline"},
            }
        )
    )
    for _ in range(5):
        await env._require_native_runtime()
    assert len(env.execution_health_checks()) == 3
    env._native.status.return_value = {"state": "failed", "failure": "kernel exited"}
    with pytest.raises(WorldEngineFaultError) as caught:
        await env._require_native_runtime()
    assert caught.value.failure.code == "native_runtime_unavailable"


async def test_health_failure_is_recorded_before_cancel_and_joined_after(monkeypatch):
    from harbor.environments import health

    events = []
    started = asyncio.Event()

    async def operation():
        started.set()
        try:
            await asyncio.Future()
        finally:
            events.append("cancelled")

    async def check():
        await started.wait()
        raise WorldEngineFaultError("actual runtime failure")

    with pytest.raises(WorldEngineFaultError):
        await health.run_with_health_checks(
            operation(),
            checks=(check,),
            on_failure=lambda error: events.append(error.failure.code),
            on_stopped=lambda: events.append("joined"),
        )
    assert events == ["world_engine_request_failed", "cancelled", "joined"]


@pytest.mark.parametrize(
    "malformed",
    [None, "mismatch", "missing_epoch", "missing_receipt", "boolean_relative"],
)
async def test_world_deadline_receipt_is_normal_and_bound_to_author_deadline(malformed):
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
    from datetime import datetime

    env = object.__new__(LifeWorldCuaEnvironment)
    env._world_deadline_at = "2026-10-12T12:00:00+08:00"
    deadline = (
        int(datetime.fromisoformat(env._world_deadline_at).timestamp()) * 1_000_000_000
    )
    receipt = {"reason": "world_deadline", "world_time_ns": deadline, "relative_ns": 10}
    status = {"epoch_ns": deadline - 10, "termination": receipt}
    if malformed == "mismatch":
        receipt["world_time_ns"] += 1
    elif malformed == "missing_epoch":
        status.pop("epoch_ns")
    elif malformed == "missing_receipt":
        status.pop("termination")
    elif malformed == "boolean_relative":
        receipt["relative_ns"] = True
    env._native = SimpleNamespace(status=AsyncMock(return_value=status))
    if malformed is None:
        assert await env.execution_termination() == receipt
    else:
        with pytest.raises(WorldEngineFaultError) as error:
            await env.execution_termination()
        assert error.value.failure.code == "native_deadline_invalid"


async def test_repeated_stop_preserves_unjoined_health_task_registry():
    entered, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    unjoined = []

    async def operation():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelling.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass

    run = asyncio.create_task(
        health.run_with_health_checks(
            operation(),
            checks=(lambda: asyncio.sleep(3600),),
            on_unjoined=unjoined.append,
            shutdown_timeout_sec=0.05,
        )
    )
    try:
        await entered.wait()
        run.cancel()
        await cancelling.wait()
        for _ in range(3):
            run.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, timeout=0.5)
        assert len(unjoined) == 1 and not unjoined[0].done()
    finally:
        release.set()
        await asyncio.gather(*unjoined, return_exceptions=True)


def handshake(status):
    from websocket import WebSocketBadStatusException

    error = WorldEngineFaultError(f"handshake {status}")
    error.__cause__ = WebSocketBadStatusException("Handshake status %d", status)
    return error


async def test_exec_handshake_5xx_defers_health_instead_of_failing_trial():
    """R191 I-36: Kubernetes exec 500 on /runtime-health ended whole Trials."""
    env = environment(healthy_payload())
    env._engine.request_privileged.side_effect = [handshake(500), healthy_payload()]
    await env._require_world_runtime()
    assert env._engine.request_privileged.await_count == 2


async def test_exec_handshake_4xx_is_still_a_failure():
    env = environment(healthy_payload())
    env._engine.request_privileged.side_effect = handshake(404)
    with pytest.raises(WorldEngineFaultError):
        await env._require_world_runtime()
