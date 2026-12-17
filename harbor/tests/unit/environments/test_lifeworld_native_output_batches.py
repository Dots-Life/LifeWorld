import json

import httpx
import pytest

from harbor.environments.lifeworld.native_client import NativeGuestClient, NativeProcess


@pytest.mark.asyncio
@pytest.mark.parametrize("fence", [None, "1"])
async def test_batch_fence_does_not_upgrade_between_empty_poll_and_release(fence):
    calls = []

    async def handler(request):
        body = json.loads(request.content)
        calls.append((request.url.path, request.headers.get("x-life-fence")))
        lease = body["params"]["lease_id"]
        if len(calls) == 1:
            client.http.headers["X-Life-Fence"] = "2"
            return httpx.Response(200, json={"pending": True, "sequence": 0})
        if request.url.path.endswith("release-output"):
            return httpx.Response(200, json={"released": True, "lease_id": lease})
        return httpx.Response(
            200,
            json={
                "pending": False,
                "sequence": 0,
                "next_sequence": 1,
                "lease_id": lease,
                "admission": {
                    "world_time_ns": 1790000000000000000,
                    "receipt": "output-batch:" + lease,
                },
                "outputs": [
                    {
                        "kind": "chunk",
                        "data_b64": "e30K",
                        "world_time_ns": 1790000000000000000,
                        "receipt": 1,
                        "eof": False,
                        "returncode": None,
                    }
                ],
            },
        )

    client = NativeGuestClient(
        "http://native.test",
        token="a" * 32,
        run_id="run",
        transport=httpx.MockTransport(handler),
    )
    if fence is not None:
        client.http.headers["X-Life-Fence"] = fence
    process = NativeProcess(
        client,
        {
            "process_id": "p",
            "log_id": "stream",
            "pid": 42,
            "epoch_ns": 1790000000000000000,
            "world_resolution_ns": 1,
        },
    )
    try:
        batch = await process.receive_batch()
        await process.release_batch(batch.lease_id)
        assert len(calls) == 3 and all(value == fence for _, value in calls)
    finally:
        await client.aclose()
