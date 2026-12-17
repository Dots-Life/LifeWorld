"""Actor health must interrupt an author workload still awaiting native output."""

import asyncio
from types import SimpleNamespace

import pytest

from experiments.unified_time.run_task_wait_probe import receive_with_health


@pytest.mark.asyncio
async def test_health_failure_interrupts_and_joins_pending_receive():
    entered, stopped = asyncio.Event(), asyncio.Event()
    failure = RuntimeError("actor model HTTP 402")

    async def receive():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def unhealthy():
        await entered.wait()
        raise failure

    sampler = asyncio.create_task(unhealthy())
    with pytest.raises(RuntimeError) as raised:
        await asyncio.wait_for(
            receive_with_health(SimpleNamespace(receive=receive), sampler), 1
        )
    assert raised.value is failure
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_output_does_not_cancel_health_monitor():
    chunk = object()

    async def receive():
        return chunk

    sampler = asyncio.create_task(asyncio.Event().wait())
    try:
        assert (
            await receive_with_health(SimpleNamespace(receive=receive), sampler)
            is chunk
        )
        assert not sampler.done()
    finally:
        sampler.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sampler


@pytest.mark.asyncio
async def test_cancelling_wait_does_not_leave_a_pending_output_reader():
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def receive():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    sampler = asyncio.create_task(asyncio.Event().wait())
    waiting = asyncio.create_task(
        receive_with_health(SimpleNamespace(receive=receive), sampler)
    )
    try:
        await entered.wait()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert stopped.is_set()
    finally:
        sampler.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sampler
