"""Real HTTP coverage for independent product subscriptions and request slots."""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager

import h11
import pytest

from lifeworld.service_ingress.admission import Admission, AdmissionError, ConnectionLimits, Limits
from lifeworld.service_ingress.registry import Registry
from lifeworld.service_ingress.server import RuntimeServer


async def eventually(predicate, timeout=10):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def fixture(tmp_path, *, runs=1, failure=None):
    backend_tasks, upstream_writers, clients = set(), set(), []
    observed = asyncio.Event()
    upstream_finished = asyncio.Event()
    active, peak = 0, 0
    by_run, per_run_peak = Counter(), Counter()

    async def backend(reader, writer):
        nonlocal active, peak
        task = asyncio.current_task()
        backend_tasks.add(task)
        upstream_writers.add(writer)
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            target = head.split(b" ", 2)[1]
            observed.set()
            if failure == "bad_response":
                writer.write(b"invalid HTTP response\r\n\r\n")
                await writer.drain()
                return
            if failure == "upstream_eof":
                return
            if b"/changes" in target:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                             b"Transfer-Encoding: chunked\r\n\r\n6\r\nready\n\r\n")
                await writer.drain()
                await reader.read()
            elif b"/hold" in target:
                # Owner cancellation/revocation retires a silent response.
                # Ordinary HTTP also permits clients to half-close uploads.
                await reader.read()
            else:
                run = target.split(b"?")[-1]
                active += 1
                by_run[run] += 1
                peak = max(peak, active)
                per_run_peak[run] = max(per_run_peak[run], by_run[run])
                try:
                    await asyncio.sleep(0.005)
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    await writer.drain()
                finally:
                    active -= 1
                    by_run[run] -= 1
        finally:
            writer.close()
            upstream_writers.discard(writer)
            backend_tasks.discard(task)
            upstream_finished.set()

    upstream = await asyncio.start_server(backend, "127.0.0.1", 0, backlog=1024)
    registry = Registry(tmp_path / "registry")
    grants = [registry.register(f"run-{i}", "products",
              url=f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}",
              lifetime_sec=120, hosts=["mail.app"]) for i in range(runs)]
    # Every run can consume its entire subscription allowance simultaneously.
    # A separate ordinary allowance remains usable, with active work bounded.
    admission = Admission(limits={"products": Limits(8, 1, runs * 3, 3)},
                          product_subscriptions=ConnectionLimits(runs, 1), wait_seconds=10)
    runtime = RuntimeServer(registry, admission=admission)
    server = await asyncio.start_server(runtime.handle, "127.0.0.1", 0, backlog=1024)

    async def send(index, path):
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        clients.append(writer)
        client = h11.Connection(h11.CLIENT)
        grant = grants[index]
        writer.write(client.send(h11.Request(method="GET", target=grant["url_path"] + path,
                     headers=[("host", "runtime.test"), ("x-lifeworld-product-host", "mail.app"),
                              *grant["headers"].items()])))
        writer.write(client.send(h11.EndOfMessage()))
        await writer.drain()
        return reader, writer

    try:
        yield runtime, registry, send, observed, upstream_finished, lambda: (peak, per_run_peak)
    finally:
        for writer in clients:
            writer.close()
        server.close()
        await runtime.close()
        await server.wait_closed()
        upstream.close()
        for writer in tuple(upstream_writers):
            writer.close()
        for task in tuple(backend_tasks):
            task.cancel()
        await asyncio.gather(*tuple(backend_tasks), return_exceptions=True)
        await upstream.wait_closed()


@pytest.mark.asyncio
async def test_330_runs_keep_ordinary_capacity_with_all_subscription_slots_full(tmp_path):
    async with fixture(tmp_path, runs=330) as (runtime, registry, send, _, _, work):
        async def subscribe(i):
            reader, writer = await send(i, "/app-api/mail/changes?views=%5B%5D")
            assert b"200 OK" in await asyncio.wait_for(reader.readuntil(b"ready\n"), 20)
            return writer

        subscriptions = await asyncio.gather(*(subscribe(i) for i in range(330)))
        assert runtime.admission.class_connections["products", "subscription"] == 330
        reader, writer = await send(0, "/app-api/mail/changes?views=%5B%5D")
        assert b"503" in await asyncio.wait_for(reader.read(), 5)
        writer.close()

        async def query(i):
            reader, writer = await send(i, f"/app-api/mail/query?run-{i}")
            response = await asyncio.wait_for(reader.read(), 20)
            assert b"200 OK" in response and response.endswith(b"ok")
            writer.close()

        # Two real requests per run also prove the same-run active limit.
        await asyncio.gather(*(query(i) for i in range(330) for _ in range(2)))
        peak, per_run_peak = work()
        assert 1 < peak <= 8
        assert len(per_run_peak) == 330 and set(per_run_peak.values()) == {1}
        assert runtime.admission.class_connections["products", "subscription"] == 330
        for writer in subscriptions:
            writer.close()
        await eventually(lambda: not runtime.tasks)
        assert not runtime.admission.runs
        assert not any(runtime.admission.class_connections.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["request", "subscription"])
@pytest.mark.parametrize("termination", ["client_eof", "owner_cancel", "revocation", "bad_response", "upstream_eof"])
async def test_all_connection_owners_release_on_terminal_paths(tmp_path, kind, termination):
    async with fixture(tmp_path, failure=termination) as (runtime, registry, send, observed, closed, _):
        path = "/app-api/mail/changes" if kind == "subscription" else "/app-api/mail/hold"
        if kind == "request" and termination == "client_eof":
            path = "/app-api/mail/query"
        reader, writer = await send(0, path)
        await asyncio.wait_for(observed.wait(), 5)
        if termination == "client_eof":
            writer.close()
        elif termination == "owner_cancel":
            await runtime.close()
        elif termination == "revocation":
            registry.revoke("run-0")
        if termination != "client_eof":
            await asyncio.wait_for(reader.read(), 5)
        await asyncio.wait_for(closed.wait(), 5)
        await eventually(lambda: not runtime.tasks)
        assert not runtime.admission.runs
        assert not any(runtime.admission.class_connections.values())
        assert runtime.admission.slots["products"]._value == 8


@pytest.mark.asyncio
async def test_ordinary_http_write_half_close_still_receives_response(tmp_path):
    async with fixture(tmp_path) as (runtime, _, send, _, _, _):
        reader, writer = await send(0, "/app-api/mail/query")
        writer.write_eof()
        response = await asyncio.wait_for(reader.read(), 5)
        assert b"200 OK" in response and response.endswith(b"ok")
        await eventually(lambda: not runtime.tasks)
        assert not runtime.admission.runs


@pytest.mark.asyncio
async def test_connection_diagnostics_are_bounded_classified_and_count_suppressed_events(caplog, monkeypatch):
    import lifeworld.service_ingress.admission as module

    monkeypatch.setattr(module, "DIAGNOSTIC_ENTRIES", 4)
    admission = Admission(limits={"products": Limits(2, 1, 1, 1)},
                          product_subscriptions=ConnectionLimits(1, 1))
    lease = admission.attach(("owner", "products"), "subscription")
    for _ in range(100):
        with pytest.raises(AdmissionError) as caught:
            admission.attach(lease.route, "subscription")
        assert caught.value.diagnosed
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "connection_class=subscription" in message and "run_connections=1" in message
    assert "oldest_connection_seconds=" in message and "events=1" in message
    # Final release flushes the suppressed count, with no content or URL.
    admission.detach(lease)
    assert len(caplog.records) == 2 and "events=99" in caplog.records[-1].getMessage()
    assert not admission._diagnostics
    owner = admission.attach(("owner", "products"), "request")
    for i in range(20):
        with pytest.raises(AdmissionError):
            admission.attach((f"other-{i}", "products"), "request")
        assert len(admission._diagnostics) <= 4
    admission.detach(owner)


@pytest.mark.asyncio
async def test_subscription_frames_and_ordinary_work_share_active_limit():
    admission = Admission(limits={"products": Limits(2, 1, 2, 2)}, wait_seconds=0.02)
    subscription = admission.attach(("run", "products"), "subscription")
    ordinary = admission.attach(("run", "products"), "request")
    try:
        async with admission.request(subscription):
            with pytest.raises(AdmissionError) as caught:
                async with admission.request(ordinary):
                    pytest.fail("ordinary request bypassed active ownership")
            assert caught.value.reason == "run_capacity_timeout"
        async with admission.request(ordinary):
            pass
    finally:
        admission.detach(subscription)
        admission.detach(ordinary)
