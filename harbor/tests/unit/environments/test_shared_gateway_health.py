"""The model observer owns an event loop independently of Trial overload."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from harbor.environments.lifeworld import gateway_health
from harbor.models.trial.outcome import ModelServiceFaultError


@pytest.fixture
def monitor(monkeypatch):
    value = gateway_health.GatewayHealthMonitor()
    monkeypatch.setattr(gateway_health, "_monitor", value)
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://model.internal:19968/v1")
    yield value
    value.executor.shutdown(wait=True, cancel_futures=True)


async def test_one_observation_serves_one_hundred_trials_despite_controller_stall(
    monitor, monkeypatch
):
    entered, completed = threading.Event(), threading.Event()
    calls = []

    async def observe(url):
        assert url == "http://model.internal:19968/health/liveliness"
        calls.append(threading.get_ident())
        entered.set()
        await asyncio.sleep(0.02)
        completed.set()

    monkeypatch.setattr(gateway_health, "probe_model_gateway", observe)
    async with asyncio.TaskGroup() as group:
        for _ in range(100):
            group.create_task(gateway_health.require_model_gateway())
        async with asyncio.timeout(1):
            while not entered.is_set():
                await asyncio.sleep(0)
        time.sleep(0.06)  # The production network observation continues elsewhere.
        assert completed.is_set()
    assert len(calls) == 1 and calls[0] != threading.get_ident()


async def test_cancelled_trial_cannot_cancel_another_trials_probe(monitor, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    async def observe(_url):
        entered.set()
        async with asyncio.timeout(1):
            while not release.is_set():
                await asyncio.sleep(0.001)

    monkeypatch.setattr(gateway_health, "probe_model_gateway", observe)
    first = asyncio.create_task(gateway_health.require_model_gateway())
    second = asyncio.create_task(gateway_health.require_model_gateway())
    try:
        async with asyncio.timeout(1):
            while not entered.is_set():
                await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not second.done()
    finally:
        release.set()
    await second


async def test_health_has_its_own_dns_executor_and_preserves_failure(
    monitor, monkeypatch
):
    loop = asyncio.get_running_loop()
    old_executor = loop._default_executor
    pool = ThreadPoolExecutor(1)
    release = threading.Event()
    occupied = pool.submit(release.wait, 2)
    loop.set_default_executor(pool)

    async def observe(_url):
        assert await asyncio.to_thread(lambda: "network") == "network"
        raise ModelServiceFaultError("independent network failure")

    monkeypatch.setattr(gateway_health, "probe_model_gateway", observe)
    try:
        with pytest.raises(ModelServiceFaultError, match="independent network failure"):
            await asyncio.wait_for(gateway_health.require_model_gateway(), 1)
    finally:
        release.set()
        occupied.result(timeout=1)
        if old_executor is not None:
            loop.set_default_executor(old_executor)
        else:
            loop._default_executor = None
        pool.shutdown(wait=True)
