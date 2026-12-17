import asyncio
from collections import defaultdict
import time

import httpx

import pytest
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from lifeworld.model_service import health
from lifeworld.model_service.io import DumpWriter


def test_faulted_evidence_returns_owned_503_for_health_and_inference(monkeypatch):
    writer = DumpWriter()
    monkeypatch.setattr(health, "dump_writer", writer)

    async def application(scope, receive, send):
        await JSONResponse({"status": "healthy"})(scope, receive, send)

    def fail():
        raise OSError("injected filesystem failure")

    try:
        client = TestClient(health.ModelEvidenceHealth(application))
        assert client.get("/health/liveliness").status_code == 200
        with pytest.raises(OSError):
            asyncio.run(writer.run(fail))
        for route in [
            "/health/liveliness",
            "/v1/messages",
            "/v1/responses",
            "/v1/chat/completions",
        ]:
            reply = client.get(route)
            assert reply.status_code == 503
            assert reply.json()["error"]["type"] == "model_evidence_unavailable"
        # Cleanup still reaches the authenticated participant route; stopping
        # inference must not prevent the controller from releasing sessions.
        assert client.delete("/participants/sessions").status_code == 200
        assert client.post("/participants/sessions").status_code == 503
    finally:
        writer.close()


def test_300_requests_preserve_order_with_bounded_sync_and_async_writes(
    monkeypatch, tmp_path
):
    writer = DumpWriter(capacity=12, workers=4)
    monkeypatch.setattr(health, "dump_writer", writer)
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(tmp_path))
    active = peak = 0
    records = defaultdict(list)

    def write(key, value):
        time.sleep(0.001)
        records[key].append(value)

    async def application(scope, receive, send):
        nonlocal active, peak
        if scope["path"] == "/health/liveliness":
            return await JSONResponse({"healthy": True})(scope, receive, send)
        key = scope["query_string"].decode()
        active += 1
        peak = max(peak, active)
        try:
            await writer.run(write, key, "request", ordering_key=key)
            writer.submit(write, key, "provider_request", ordering_key=key)
            writer.submit(write, key, "provider_size", ordering_key=key)
            for value in ["wire", "stream_0", "stream_1", "done"]:
                await writer.run(write, key, value, ordering_key=key)
            await JSONResponse({"ok": True})(scope, receive, send)
        finally:
            active -= 1

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=health.ModelEvidenceHealth(application)),
            base_url="http://local",
        ) as client:
            async with asyncio.TaskGroup() as group:
                requests = [
                    group.create_task(client.post("/v1/messages?" + str(n)))
                    for n in range(300)
                ]
                for _ in range(5):
                    await asyncio.sleep(0.01)
                    reply = await asyncio.wait_for(
                        client.get("/health/liveliness"), 0.2
                    )
                    assert reply.status_code == 200
            assert all(task.result().status_code == 200 for task in requests)

    try:
        asyncio.run(scenario())
        assert peak == writer.request_limit == 4
        assert len(records) == 300
        assert all(
            row
            == [
                "request",
                "provider_request",
                "provider_size",
                "wire",
                "stream_0",
                "stream_1",
                "done",
            ]
            for row in records.values()
        )
        writer.check_health()
    finally:
        writer.close()
