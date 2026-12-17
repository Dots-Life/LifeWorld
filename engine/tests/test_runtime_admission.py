import asyncio

import pytest

from lifeworld.service_ingress.admission import Admission, AdmissionError, Limits


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["products", "models", "artifacts"])
async def test_per_run_backpressure_cannot_take_other_runs_or_time_capacity(scope, monkeypatch):
    # Exercise timeout/release without inheriting the production bundle queue's
    # ten-minute budget; this fixture owns all three tested scope deadlines.
    from lifeworld.service_ingress.admission import SCOPE_WAIT_SECONDS

    monkeypatch.setitem(SCOPE_WAIT_SECONDS, "artifacts", 0.03)
    admission = Admission(
        limits={scope: Limits(2, 1, 6, 4), "time": Limits(1, 1, 2, 1)},
        wait_seconds=0.03,
    )
    a, b, clock = ("a", scope), ("b", scope), ("a", "time")
    a, waiting_a, b, clock = [admission.attach(route, "request") for route in (a, a, b, clock)]
    try:
        async with admission.request(a):

            async def blocked():
                async with admission.request(waiting_a):
                    raise AssertionError(
                        "same-run work entered before ownership was released"
                    )

            waiting = asyncio.create_task(blocked())
            await asyncio.sleep(0)
            async with admission.request(b), admission.request(clock):
                pass
            with pytest.raises(AdmissionError) as error:
                await waiting
            assert error.value.reason == "run_capacity_timeout"
        # Timeout/cancellation must return both run and global capacity.
        async with admission.request(a):
            waiting = asyncio.create_task(blocked())
            await asyncio.sleep(0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        async with admission.request(a), admission.request(b):
            pass
    finally:
        for route in (a, waiting_a, b, clock):
            admission.detach(route)
    assert not admission.runs
    assert not any(admission.connections.values())


@pytest.mark.asyncio
async def test_bounded_authenticated_connections_are_released_independently():
    admission = Admission(
        limits={"products": Limits(1, 1, 2, 1), "time": Limits(1, 1, 1, 1)}
    )
    a = admission.attach(("a", "products"), "request")
    with pytest.raises(AdmissionError):
        admission.attach(("a", "products"), "request")
    b = admission.attach(("b", "products"), "request")
    with pytest.raises(AdmissionError):
        admission.attach(("c", "products"), "request")
    clock = admission.attach(("a", "time"), "request")
    async with admission.request(clock):
        pass
    for route in (a,b,clock):
        admission.detach(route)
    assert not admission.runs
