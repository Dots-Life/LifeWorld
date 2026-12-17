import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest

from harbor.environments import health as execution_health
from harbor.environments.lifeworld import gateway_health
from harbor.models.trial.outcome import ModelServiceFaultError, WorldEngineFaultError
from harbor.trial.trial import Trial


@pytest.fixture
def gateway_transport(monkeypatch):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://model.internal:19968/v1")
    client_type = httpx.AsyncClient

    def install(handler):
        def client(**kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False
            assert kwargs["timeout"] == gateway_health.PROBE_TIMEOUT_SEC
            return client_type(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(gateway_health.httpx, "AsyncClient", client)

    return install


@pytest.fixture
def gateway_backoff(monkeypatch):
    backoff = AsyncMock()
    monkeypatch.setattr(gateway_health, "sleep", backoff)
    return backoff


async def test_gateway_probe_is_health_only(gateway_transport):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200)

    gateway_transport(respond)
    await gateway_health.probe_model_gateway()
    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert str(requests[0].url) == "http://model.internal:19968/health/liveliness"
    assert "authorization" not in requests[0].headers


@pytest.mark.parametrize("status", [301, 400, 401, 403, 404])
async def test_gateway_rejects_unhealthy_or_redirected_endpoint(
    gateway_transport, gateway_backoff, status
):
    handler = Mock(return_value=httpx.Response(status))
    gateway_transport(handler)
    with pytest.raises(ModelServiceFaultError, match=f"HTTP {status}") as caught:
        await gateway_health.probe_model_gateway()
    assert caught.value.failure.owner == "model_service"
    assert caught.value.failure.code == "model_gateway_unavailable"
    assert caught.value.failure.retryable is False
    handler.assert_called_once()
    gateway_backoff.assert_not_awaited()


@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ReadTimeout])
async def test_gateway_connection_failures_have_model_service_ownership(
    gateway_transport, gateway_backoff, error_type, caplog
):
    calls = 0

    def fail(request):
        nonlocal calls
        calls += 1
        raise error_type("unreachable", request=request)

    gateway_transport(fail)
    with pytest.raises(ModelServiceFaultError, match=error_type.__name__) as caught:
        await gateway_health.probe_model_gateway()
    assert caught.value.failure.owner == "model_service"
    assert caught.value.failure.retryable is True
    assert calls == gateway_health.PROBE_ATTEMPTS
    assert gateway_backoff.await_count == gateway_health.PROBE_ATTEMPTS - 1
    delays = [args.args[0] for args in gateway_backoff.await_args_list]
    # Exponential backoff with +-25% jitter grows across attempts and stays bounded.
    assert delays[0] < delays[-1]
    assert all(0.0 <= d <= gateway_health.RETRY_MAX_SEC * 1.25 + 1e-6 for d in delays)
    assert f"{gateway_health.PROBE_ATTEMPTS} consecutive failed probes" in str(caught.value)
    assert f"{gateway_health.PROBE_ATTEMPTS} consecutive failed probes" in caplog.text


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, 503, 429])
async def test_transient_gateway_failure_recovers_and_resets_window(
    gateway_transport, gateway_backoff, caplog, failure
):
    # A successful invocation closes its failure window. The next invocation
    # still gets its full attempt budget, even after the previous one retried.
    responses = iter([failure, 200, failure, failure, 200])
    calls = 0

    def respond(request):
        nonlocal calls
        calls += 1
        result = next(responses)
        if isinstance(result, int):
            return httpx.Response(result)
        raise result("transient deadline", request=request)

    gateway_transport(respond)
    with caplog.at_level(logging.INFO, logger=gateway_health.__name__):
        await gateway_health.probe_model_gateway()
        assert calls == 2
        await gateway_health.probe_model_gateway()
    assert calls == 5
    assert gateway_backoff.await_count == 3
    assert "recovered" in caplog.text
    assert f"probe 2/{gateway_health.PROBE_ATTEMPTS} after" in caplog.text
    assert f"probe 3/{gateway_health.PROBE_ATTEMPTS} after" in caplog.text


async def test_persistent_gateway_503_exhausts_the_bounded_window(
    gateway_transport, gateway_backoff
):
    handler = Mock(return_value=httpx.Response(503))
    gateway_transport(handler)
    with pytest.raises(ModelServiceFaultError, match="HTTP 503"):
        await gateway_health.probe_model_gateway()
    assert handler.call_count == gateway_health.PROBE_ATTEMPTS
    assert gateway_backoff.await_count == gateway_health.PROBE_ATTEMPTS - 1


async def test_each_probe_has_a_total_deadline(
    gateway_transport, gateway_backoff, monkeypatch
):
    monkeypatch.setattr(gateway_health, "PROBE_TIMEOUT_SEC", 0.02)
    started = 0
    cancelled = 0

    async def blocked(request):
        nonlocal started, cancelled
        started += 1
        try:
            await asyncio.Event().wait()
        finally:
            cancelled += 1

    gateway_transport(blocked)
    with pytest.raises(
        ModelServiceFaultError, match=f"{gateway_health.PROBE_ATTEMPTS} consecutive"
    ):
        await asyncio.wait_for(gateway_health.probe_model_gateway(), timeout=1)
    assert started == cancelled == gateway_health.PROBE_ATTEMPTS
    assert gateway_backoff.await_count == gateway_health.PROBE_ATTEMPTS - 1


@pytest.mark.parametrize(
    "url",
    [
        "",
        "file:///tmp/gateway",
        "http://user:secret@host",
        "http://[",
        "http://host/api",
        "http://host:invalid",
        "http://host:65536",
        "http://host:0",
    ],
)
async def test_gateway_configuration_fails_closed(monkeypatch, gateway_backoff, url):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", url)
    client = Mock()
    monkeypatch.setattr(gateway_health.httpx, "AsyncClient", client)
    with pytest.raises(ModelServiceFaultError) as caught:
        await gateway_health.probe_model_gateway()
    assert caught.value.failure.code == "model_gateway_configuration_invalid"
    assert "secret" not in str(caught.value)
    assert caught.value.failure.retryable is False
    client.assert_not_called()
    gateway_backoff.assert_not_awaited()


@pytest.mark.parametrize("stage", ["probe", "backoff"])
async def test_gateway_recovery_remains_immediately_cancellable(
    gateway_transport, monkeypatch, stage
):
    waiting = asyncio.Event()
    stopped = asyncio.Event()
    requests = 0

    async def block(*_args):
        waiting.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def respond(request):
        nonlocal requests
        requests += 1
        if stage == "probe":
            await block()
        return httpx.Response(503)

    gateway_transport(respond)
    if stage == "backoff":
        monkeypatch.setattr(gateway_health, "sleep", block)
    checking = asyncio.create_task(gateway_health.probe_model_gateway())
    await asyncio.wait_for(waiting.wait(), timeout=1)
    checking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(checking, timeout=1)
    assert stopped.is_set()
    assert requests == 1


async def test_gateway_recovery_cannot_conceal_a_world_runtime_fault(
    gateway_transport, monkeypatch
):
    recovering = asyncio.Event()
    probe_stopped = asyncio.Event()
    operation_stopped = asyncio.Event()
    handler = Mock(return_value=httpx.Response(503))
    gateway_transport(handler)

    async def backoff(_delay):
        recovering.set()
        try:
            await asyncio.Event().wait()
        finally:
            probe_stopped.set()

    async def world_check():
        await recovering.wait()
        raise WorldEngineFaultError("world persistence failed", retryable=False)

    async def operation():
        try:
            await asyncio.Event().wait()
        finally:
            operation_stopped.set()

    monkeypatch.setattr(gateway_health, "sleep", backoff)
    with pytest.raises(WorldEngineFaultError, match="world persistence"):
        await asyncio.wait_for(
            execution_health.run_with_health_checks(
                operation(),
                checks=(gateway_health.probe_model_gateway, world_check),
            ),
            timeout=1,
        )
    assert handler.call_count == 1
    assert probe_stopped.is_set()
    assert operation_stopped.is_set()


async def test_gateway_loss_cancels_running_execution(monkeypatch):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def operation():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def unavailable():
        await started.wait()
        raise ModelServiceFaultError("gateway stopped")

    monkeypatch.setattr(gateway_health, "require_model_gateway", unavailable)
    with pytest.raises(ModelServiceFaultError, match="gateway stopped"):
        await execution_health.run_with_health_checks(
            operation(), checks=(gateway_health.require_model_gateway,)
        )
    assert stopped.is_set()


async def test_gateway_is_checked_again_during_execution(monkeypatch):
    calls = 0
    stopped = asyncio.Event()

    async def health():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ModelServiceFaultError("gateway stopped after startup")

    async def operation():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(gateway_health, "require_model_gateway", health)
    monkeypatch.setattr(execution_health, "HEALTH_INTERVAL_SEC", 0)
    with pytest.raises(ModelServiceFaultError, match="after startup"):
        await execution_health.run_with_health_checks(
            operation(), checks=(gateway_health.require_model_gateway,)
        )
    assert calls == 2
    assert stopped.is_set()


async def test_external_cancellation_closes_execution_and_monitor(monkeypatch):
    checking = asyncio.Event()
    operation_stopped = asyncio.Event()
    monitor_stopped = asyncio.Event()

    async def operation():
        try:
            await asyncio.Event().wait()
        finally:
            operation_stopped.set()

    async def health():
        checking.set()
        try:
            await asyncio.Event().wait()
        finally:
            monitor_stopped.set()

    monkeypatch.setattr(gateway_health, "require_model_gateway", health)
    running = asyncio.create_task(
        execution_health.run_with_health_checks(
            operation(), checks=(gateway_health.require_model_gateway,)
        )
    )
    await checking.wait()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert operation_stopped.is_set()
    assert monitor_stopped.is_set()


@pytest.mark.parametrize("fails", [False, True])
async def test_execution_result_preserved_and_health_monitor_closed(monkeypatch, fails):
    checking = asyncio.Event()
    stopped = asyncio.Event()

    async def health():
        checking.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def operation():
        await checking.wait()
        if fails:
            raise ValueError("native failure")
        return "delivered"

    monkeypatch.setattr(gateway_health, "require_model_gateway", health)
    if fails:
        with pytest.raises(ValueError, match="native failure"):
            await execution_health.run_with_health_checks(
                operation(), checks=(gateway_health.require_model_gateway,)
            )
    else:
        assert (
            await execution_health.run_with_health_checks(
                operation(), checks=(gateway_health.require_model_gateway,)
            )
            == "delivered"
        )
    assert stopped.is_set()


async def test_trial_rejects_gateway_failure_before_machine_allocation(monkeypatch):
    check = AsyncMock(side_effect=ModelServiceFaultError("gateway stopped"))
    monkeypatch.setattr("harbor.trial.trial.require_model_gateway", check)
    trial = Trial.__new__(Trial)
    trial._initialize_run_result = AsyncMock()
    trial._prepared = False
    trial._runtime_capability_is_bound = Mock(return_value=True)
    trial._setup_environment = AsyncMock()
    with pytest.raises(ModelServiceFaultError, match="gateway stopped"):
        await trial.prepare()
    trial._setup_environment.assert_not_awaited()


