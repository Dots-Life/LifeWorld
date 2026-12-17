import asyncio
import base64
import hashlib
import json

import httpx
import pytest

from harbor.environments.lifeworld.native_client import (
    _complete_cancellable,
    NativeClock,
    NativeGuestClient,
    NativeGuestError,
    NativeProcess,
)


EPOCH = 1_790_000_000_000_000_000


@pytest.mark.asyncio
async def test_candidate_discovery_keeps_the_same_causal_frozen_cut():
    cut = dict(
        observed_exit_ns=10,
        users_frozen_ns=11,
        filesystem_frozen_ns=12,
        receipt_world_time_ns=13,
        receipt=7,
        finalization_world_time_ns=14,
    )
    listing = dict(
        status="listed",
        files=[],
        directory_count=1,
        entry_count=0,
        total_bytes=0,
        error=None,
    )
    calls = []

    async def handler(request):
        calls.append((request.url.path, json.loads(request.content)["params"]))
        return httpx.Response(200, json=dict(listing=listing, cut=cut))

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        value = await client.snapshot_discover("/home/user/Documents", {"max_files": 5})
        assert value == dict(listing=listing, cut=cut)
        assert calls == [
            (
                "/snapshot/discover",
                {"path": "/home/user/Documents", "policy": {"max_files": 5}},
            )
        ]
        cut["filesystem_frozen_ns"] = 15
        with pytest.raises(NativeGuestError, match="causally ordered"):
            await client.snapshot_discover("/home/user/Documents", {"max_files": 5})
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_cancellable_native_process_open_cleans_up_late_result():
    release = asyncio.Event()
    cleaned = asyncio.Event()
    cleanup_values = []

    async def late_process():
        await release.wait()
        return "opened-process"

    async def cleanup(value):
        cleanup_values.append(value)
        cleaned.set()

    pending = asyncio.create_task(
        _complete_cancellable(late_process(), cleanup=cleanup)
    )
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, timeout=0.1)

    release.set()
    await asyncio.wait_for(cleaned.wait(), timeout=1)
    assert cleanup_values == ["opened-process"]


@pytest.mark.asyncio
async def test_force_close_reaches_owner_and_preserves_primary_exit_receipt():
    calls = []

    async def handler(request):
        calls.append((request.url.path, json.loads(request.content)["params"]))
        return httpx.Response(
            200,
            json={
                "kind": "exit",
                "receipt": 31,
                "world_time_ns": EPOCH + 30,
                "finalization_world_time_ns": EPOCH + 31,
                "returncode": -9,
            },
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    process = NativeProcess(
        client,
        {
            "process_id": "p",
            "log_id": "stream",
            "pid": 42,
            "epoch_ns": EPOCH,
            "world_resolution_ns": 1,
        },
    )
    try:
        with pytest.raises(ValueError, match="boolean"):
            await process.close(force=1)
        result = await process.close(force=True)
        assert calls == [("/process/p/close", {"force": True})]
        assert (
            result.returncode == -9 and result.finalization_world_time_ns == EPOCH + 31
        )
        assert client.terminal and process.closed
        assert await process.close(force=True) is result
        assert len(calls) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_retry_preserves_mutation_identity_and_world_receipt():
    calls = []

    async def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            raise httpx.ReadError("response lost after native write")
        return httpx.Response(200, json={"world_time_ns": EPOCH + 25, "receipt": 71})

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        value = await client._request("/process/p/send", {"data_b64": "R08K"})
        assert value == {"world_time_ns": EPOCH + 25, "receipt": 71}
        assert calls[0] == calls[1]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_chunk_evidence_ack_and_exit_have_distinct_ownership():
    calls = []

    async def handler(request):
        path, body = request.url.path, json.loads(request.content)
        calls.append(path)
        if path == "/process/open":
            assert body["params"]["episode_primary"] is True
            value = {
                "process_id": "p",
                "log_id": "stream",
                "pid": 42,
                "epoch_ns": EPOCH,
                "world_resolution_ns": 1_000_000_000,
            }
        elif path == "/process/p/receive":
            packet = (
                {
                    "kind": "chunk",
                    "data_b64": "aGkK",
                    "receipt": 21,
                    "world_time_ns": EPOCH + 20,
                    "eof": False,
                    "returncode": None,
                }
                if body["sequence"] == 0
                else {
                    "kind": "exit",
                    "receipt": 31,
                    "world_time_ns": EPOCH + 30,
                    "finalization_world_time_ns": EPOCH + 31,
                    "returncode": 0,
                }
            )
            value = {"pending": False, "sequence": body["sequence"], "output": packet}
        elif path == "/process/p/ack":
            value = {"acknowledged": True}
        elif path == "/evidence/read":
            value = {"content_b64": base64.b64encode(b"hi\n").decode(), "length": 3}
        elif path.startswith("/clock/"):
            value = {"world_time_ns": EPOCH + 25, "receipt": body["params"]["identity"]}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=value)

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        process = await client.open_native_process(
            ["claude"], {}, "/home/user", episode_primary=True
        )
        chunk = await process.receive()
        assert chunk.data == b"hi\n" and chunk.world_time_ns == EPOCH + 20
        assert await client.read_evidence("stream", "stdout.jsonl") == b"hi\n"
        assert "/process/p/ack" not in calls
        with pytest.raises(NativeGuestError, match="requires ACK"):
            await process.receive()
        async with process.clock.operation("stdio:stream:frame") as cut:
            assert cut.world_time_ns == EPOCH + 25
            await process.acknowledge(chunk.receipt)
        exited = await process.receive()
        assert exited.world_time_ns == EPOCH + 30
        assert exited.finalization_world_time_ns == EPOCH + 31
        with pytest.raises(NativeGuestError, match="does not belong"):
            await process.acknowledge(exited.receipt)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_run_identity_cannot_change():
    async def handler(request):
        return httpx.Response(
            200,
            json={
                "run_id": "another-run",
                "state": "ready",
                "epoch_ns": EPOCH,
                "world_resolution_ns": 1,
            },
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(NativeGuestError, match="another run"):
            await client.start()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_cancelled_clock_admission_finishes_after_receipt():
    admitted, release = asyncio.Event(), asyncio.Event()
    paths = []

    async def handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/begin"):
            admitted.set()
            await release.wait()
        return httpx.Response(
            200, json={"world_time_ns": EPOCH + 10, "receipt": "owner"}
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    clock = NativeClock(client, epoch_ns=EPOCH, world_resolution_ns=1)

    async def work():
        async with clock.operation("owner"):
            raise AssertionError("cancelled admission must not enter work")

    task = asyncio.create_task(work())
    try:
        await admitted.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert paths == ["/clock/begin", "/clock/finish"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_cancelled_rejected_admission_does_not_finish_another_owner():
    admitted, release = asyncio.Event(), asyncio.Event()
    paths = []

    async def handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/begin"):
            admitted.set()
            await release.wait()
            return httpx.Response(400, json={"error": "identity already exists"})
        return httpx.Response(
            200, json={"world_time_ns": EPOCH + 10, "receipt": "owner"}
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    clock = NativeClock(client, epoch_ns=EPOCH, world_resolution_ns=1)

    async def work():
        async with clock.operation("owner"):
            raise AssertionError("rejected admission must not enter work")

    task = asyncio.create_task(work())
    try:
        await admitted.wait()
        task.cancel()
        release.set()
        with pytest.raises(NativeGuestError, match="identity already exists"):
            await task
        assert paths == ["/clock/begin"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_cancelled_close_retains_receipt_and_concurrent_close_runs_once():
    closing, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def handler(request):
        requests.append(request.url.path)
        closing.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "kind": "exit",
                "receipt": 31,
                "world_time_ns": EPOCH + 30,
                "finalization_world_time_ns": EPOCH + 31,
                "returncode": 0,
            },
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    process = NativeProcess(
        client,
        {
            "process_id": "p",
            "log_id": "stream",
            "pid": 42,
            "epoch_ns": EPOCH,
            "world_resolution_ns": 1,
        },
    )
    task = asyncio.create_task(process.close())
    try:
        await closing.wait()
        task.cancel()
        second = asyncio.create_task(process.close())
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        receipt = await second
        assert process.closed
        assert process.terminal == receipt
        assert await process.close() == receipt
        assert requests == ["/process/p/close"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_cancelled_spawn_cleans_up_an_admitted_late_process():
    spawning, release = asyncio.Event(), asyncio.Event()
    closed = []

    async def handler(request):
        if request.url.path.endswith("/close"):
            closed.append("p")
            return httpx.Response(
                200,
                json={
                    "kind": "exit",
                    "receipt": 31,
                    "world_time_ns": EPOCH + 30,
                    "finalization_world_time_ns": EPOCH + 31,
                    "returncode": -9,
                },
            )
        spawning.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "process_id": "p",
                "log_id": "stream",
                "pid": 42,
                "epoch_ns": EPOCH,
                "world_resolution_ns": 1,
            },
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    task = asyncio.create_task(client.open_native_process(["sleep", "600"], {}, "/"))
    try:
        await spawning.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=0.1)
        release.set()
        async with asyncio.timeout(1):
            while "p" in client.processes or not closed:
                await asyncio.sleep(0.001)
        assert client.processes == {}
        assert closed == ["p"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_long_operation_polls_same_request_without_consuming_transport_retries():
    calls = []

    async def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) < 6:
            return httpx.Response(
                202, json={"pending": True, "request_id": body["request_id"]}
            )
        return httpx.Response(200, json={"receipt": 71, "world_time_ns": EPOCH + 25})

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        value = await client._request("/process/p/send", {"data_b64": "R08K"})
        assert value["receipt"] == 71 and len(calls) == 6
        assert all(row == calls[0] for row in calls)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", [False, True])
async def test_request_framing_timeout_reuses_exact_owned_request(mutation):
    calls = []

    async def handler(request):
        calls.append(json.loads(request.content))
        return (
            httpx.Response(408, json={"error": "request budget or framing failed"})
            if len(calls) == 1
            else httpx.Response(200, json={"ok": True})
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        assert await client._request(
            "/process/p/receive", {"sequence": 3}, mutation=mutation
        ) == {"ok": True}
        assert calls[0] == calls[1]
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status, expected", [(408, 3), (504, 1), (400, 1)])
async def test_framing_retry_is_bounded_and_never_reexecutes_failed_operation(
    status, expected
):
    calls = []

    async def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(status, json={"error": "failed"})

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(NativeGuestError, match=f"HTTP {status}"):
            await client._request("/start", {})
        assert len(calls) == expected
        assert all(call == calls[0] for call in calls)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [502, 503, 504])
async def test_non_json_gateway_response_recovers_same_frozen_mutation(status):
    requests = []
    params = {"data_b64": "R08K"}

    async def handler(request):
        requests.append((request.content, request.headers["x-life-fence"]))
        assert request.headers["connection"] == "close"
        if len(requests) == 1:
            # A newer controller and the caller must not change what was
            # already admitted, even while the first response is ambiguous.
            client.http.headers["X-Life-Fence"] = "2"
            params["data_b64"] = "bmV3IGlucHV0"
            return httpx.Response(
                status,
                text="<html>upstream unavailable</html>",
                headers={"content-type": "text/html"},
            )
        return httpx.Response(200, json={"world_time_ns": EPOCH + 25, "receipt": 71})

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    client.http.headers["X-Life-Fence"] = "1"
    try:
        receipt = await client._request("/process/p/send", params)
        assert receipt["receipt"] == 71
        assert len(requests) == 2 and requests[0] == requests[1]
        assert json.loads(requests[1][0])["params"]["data_b64"] == "R08K"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_gateway_failure_retains_safe_http_diagnostics_and_output_cursor(
    monkeypatch,
):
    from harbor.environments.lifeworld import native_client as module

    # Gateway faults retry inside a bounded budget; keep this test fast.
    monkeypatch.setattr(module, "_GATEWAY_RETRY_BUDGET_SEC", 0.2)
    monkeypatch.setattr(module, "_GATEWAY_RETRY_MAX_DELAY_SEC", 0.05)
    requests = []
    html = b"<html>Bearer aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa</html>"

    async def handler(request):
        requests.append(request.content)
        return httpx.Response(503, content=html, headers={"content-type": "text/html"})

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(NativeGuestError) as captured:
            await client._request("/process/p/receive", {"sequence": 9}, mutation=False)
        assert len(requests) >= 3 and len(set(requests)) == 1
        detail = captured.value.diagnostics
        assert detail == {
            "run_id": "run",
            "method": "POST",
            "path": "/process/p/receive",
            "request_id": None,
            "sequence": 9,
            "attempt": len(requests),
            "http_status": 503,
            "content_type": "text/html",
            "body_bytes": len(html),
            "body_sha256": hashlib.sha256(html).hexdigest(),
        }
        assert "a" * 32 not in str(captured.value)
        assert "HTTP 503" in str(captured.value)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body,content_type",
    [
        (200, b"", "application/json"),
        (200, b"[]", "application/json"),
        (200, b'{"receipt": 7}', "text/html"),
        (202, b"not json", "application/json"),
        (
            504,
            b'{"success": false, "error": "native operation exceeded its host budget"}',
            "application/json",
        ),
    ],
)
async def test_invalid_success_and_native_operation_failure_are_not_retried(
    status, body, content_type
):
    requests = []

    async def handler(request):
        requests.append(request.content)
        return httpx.Response(
            status, content=body, headers={"content-type": content_type}
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(NativeGuestError) as captured:
            await client._request("/process/p/send", {"data_b64": "R08K"})
        assert len(requests) == 1
        assert captured.value.diagnostics is not None
        assert captured.value.diagnostics["http_status"] == status
        assert (
            captured.value.diagnostics["request_id"]
            == json.loads(requests[0])["request_id"]
        )
    finally:
        await client.aclose()




async def _wait_for_handler(handler):
    await handler


@pytest.mark.asyncio
@pytest.mark.parametrize("capabilities", [None, [], "native_output_batches"])
async def test_preparation_rejects_bundle_without_current_batch_capability(
    capabilities,
):
    async def handler(request):
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "state": "ready",
                "epoch_ns": EPOCH,
                "world_resolution_ns": 1,
                "capabilities": capabilities,
            },
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(
            NativeGuestError, match="matching Harbor and native runtime"
        ):
            await client.start()
        assert client.clock is None
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_native_status_coalesces_concurrent_readers_without_caching():
    started, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def handler(request):
        requests.append(request)
        started.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "state": "ready",
                "capabilities": ["native_output_batches"],
            },
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        first = asyncio.create_task(client.status())
        await started.wait()
        second = asyncio.create_task(client.status())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert (await second)["state"] == "ready"
        assert len(requests) == 1
        await client.status()
        assert len(requests) == 2
    finally:
        await client.aclose()




@pytest.mark.asyncio
async def test_closing_native_client_retires_shared_status_request():
    started, retired = asyncio.Event(), asyncio.Event()

    async def handler(request):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            retired.set()

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    observer = asyncio.create_task(client.status())
    await started.wait()
    await client.aclose()
    with pytest.raises(asyncio.CancelledError):
        await observer
    assert retired.is_set() and client.http.is_closed


@pytest.mark.asyncio
async def test_error_connection_retires_before_its_pool_slot_is_released():
    from harbor.environments.lifeworld.native_client import _RetiringResponseStream

    lifecycle = []

    class Network:
        async def aclose(self):
            lifecycle.append("connection_closed")

    class ResponseBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"error body"

        async def aclose(self):
            lifecycle.append("pool_slot_released")

    stream = _RetiringResponseStream(ResponseBody(), Network())
    assert b"".join([part async for part in stream]) == b"error body"
    await stream.aclose()
    assert lifecycle == ["connection_closed", "pool_slot_released"]


@pytest.mark.asyncio
async def test_status_observer_joining_during_cancellation_gets_a_fresh_read():
    """The last observer leaving cancels its read; a new one must not inherit it."""
    started, cleanup_started, cleanup_release = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    requests = 0

    async def request(*args, **kwargs):
        nonlocal requests
        requests += 1
        if requests == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Closing a cancelled HTTP exchange can itself suspend.
                cleanup_started.set()
                await cleanup_release.wait()
                raise
        return {
            "run_id": "run",
            "state": "ready",
            "capabilities": ["native_output_batches"],
        }

    client = object.__new__(NativeGuestClient)
    client.run_id = "run"
    client._status_task = None
    client._status_waiters = 0
    client._request = request
    first = asyncio.create_task(client.status())
    await started.wait()
    first.cancel()
    await cleanup_started.wait()
    second = asyncio.create_task(client.status())
    await asyncio.sleep(0)
    cleanup_release.set()
    first_result, second_result = await asyncio.gather(
        first, second, return_exceptions=True
    )
    assert isinstance(first_result, asyncio.CancelledError)
    assert second_result["state"] == "ready"
    assert requests == 2


@pytest.mark.asyncio
async def test_empty_gateway_502_recovers_after_fast_retries_within_budget(monkeypatch):
    """R134: empty Nex 502s outlasted three 50 ms retries while the guest stayed up."""
    from harbor.environments.lifeworld import native_client as module

    delays = []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        delays.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(module.asyncio, "sleep", fake_sleep)
    calls = []

    async def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) <= 5:
            return httpx.Response(502, content=b"")
        return httpx.Response(200, json={"receipt": 9})

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        value = await client._request("/process/p/release-output", {"lease_id": "l"})
        assert value["receipt"] == 9
        assert len(calls) == 6 and all(call == calls[0] for call in calls)
        assert delays[:2] == [0.05, 0.05] and delays[2:] == [0.5, 1.0, 2.0]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_gateway_retry_budget_is_bounded(monkeypatch):
    from harbor.environments.lifeworld import native_client as module

    monkeypatch.setattr(module, "_GATEWAY_RETRY_BUDGET_SEC", 0.3)
    monkeypatch.setattr(module, "_GATEWAY_RETRY_MAX_DELAY_SEC", 0.1)
    calls = []

    async def handler(request):
        calls.append(1)
        return httpx.Response(502, content=b"")

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(NativeGuestError, match="HTTP 502"):
            await client._request("/status", mutation=False, get=True)
        assert 3 <= len(calls) <= 8
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_non_replayable_request_still_fails_fast_on_gateway_502():
    calls = []

    async def handler(request):
        calls.append(1)
        return httpx.Response(502, content=b"")

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(NativeGuestError):
            await client._request("/workspace/files", {"path": "/"}, mutation=False)
        assert len(calls) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_fresh_status_never_joins_an_earlier_in_flight_read():
    """R134: bootstrap verification joined a read dispatched before bootstrap."""
    started, release = asyncio.Event(), asyncio.Event()
    responses = []

    async def handler(request):
        responses.append(1)
        if len(responses) == 1:
            started.set()
            await release.wait()
            return httpx.Response(
                200,
                json={
                    "run_id": "run",
                    "state": "ready",
                    "handoff": {},
                    "capabilities": ["native_output_batches"],
                },
            )
        return httpx.Response(
            200,
            json={
                "run_id": "run",
                "state": "ready",
                "handoff": {"world_initial_input_ns": 5},
                "capabilities": ["native_output_batches"],
            },
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    try:
        monitor = asyncio.create_task(client.status())
        await started.wait()
        fresh = await client.status(fresh=True)
        assert fresh["handoff"]["world_initial_input_ns"] == 5
        release.set()
        assert (await monitor)["handoff"] == {}
        assert len(responses) == 2
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_close_deadline_covers_pending_polls_and_stalled_http(monkeypatch):
    import harbor.environments.lifeworld.native_client as module

    monkeypatch.setattr(module, "_PROCESS_CLOSE_BUDGET_SEC", 0.04)
    for pending in (True, False):
        calls = []

        async def handler(request):
            body = json.loads(request.content)
            calls.append(body["request_id"])
            await asyncio.sleep(0.01 if pending else 30)
            return httpx.Response(
                202, json={"pending": True, "request_id": body["request_id"]}
            )

        client = NativeGuestClient(
            "http://native.test",
            token="a" * 32,
            run_id="run",
            transport=httpx.MockTransport(handler),
        )
        try:
            with pytest.raises(module.NativeGuestError) as failure:
                await client._request("/process/p/close", {"force": True})
            assert failure.value.diagnostics["cause"] == "process_close_deadline"
            assert len(set(calls)) == 1
        finally:
            await client.aclose()
