"""Unit tests for v3.8 P0 resilience fixes: I-2 (artifact lease recovery) and I-4 (channels)."""

from __future__ import annotations

from pathlib import Path
import httpx
import pytest

from harbor.agents.lifeworld.events import project
from harbor.environments.lifeworld.engine_artifact_store import EngineArtifactStore
from harbor.environments.lifeworld.engine_runtime import _IDEMPOTENT_PRIVILEGED_POSTS
from harbor.environments.lifeworld.native_client import (
    NativeGuestClient,
    NativeGuestError,
)


def test_i2_engine_artifact_store_recovers_dead_and_expired_owner(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    env_dir = tmp_path / "task"
    env_dir.mkdir()

    now = [1000.0]
    alive = [True]
    s1 = EngineArtifactStore(
        root,
        "ns",
        "sess-1",
        lease_ttl_sec=60.0,
        now_fn=lambda: now[0],
        pid_alive_fn=lambda _pid: alive[0],
        hostname="host-a",
    )
    run_dir = s1.staging_directory(env_dir)
    assert (run_dir / ".owner.json").is_file()

    # Live owner on same host must still fail closed.
    s2 = EngineArtifactStore(
        root,
        "ns",
        "sess-1",
        lease_ttl_sec=60.0,
        now_fn=lambda: now[0],
        pid_alive_fn=lambda _pid: alive[0],
        hostname="host-a",
    )
    with pytest.raises(ValueError, match="already has an owner"):
        s2.staging_directory(env_dir)

    # Dead PID allows idempotent recovery.
    alive[0] = False
    recovered = s2.staging_directory(env_dir)
    assert recovered == run_dir
    assert s2.has_run()

    # Expired lease on a different host also recovers cleanly.
    now[0] = 2000.0
    s3 = EngineArtifactStore(
        root,
        "ns",
        "sess-1",
        lease_ttl_sec=60.0,
        now_fn=lambda: now[0],
        pid_alive_fn=lambda _pid: True,
        hostname="host-b",
    )
    assert s3.staging_directory(env_dir) == run_dir
    s3.release()
    assert not s3.has_run()


def test_i4_events_project_handles_unhashable_list_type_field() -> None:
    schema_payload = {
        "type": ["string", "null"],
        "data": "not-binary",
        "nested": [{"type": ["integer", "string"], "value": 42}],
    }
    projected = project(schema_payload)
    assert projected["type"] == ["string", "null"]
    assert projected["nested"][0]["value"] == 42


def test_i4_questions_status_is_in_idempotent_privileged_posts() -> None:
    assert "/questions/status" in _IDEMPOTENT_PRIVILEGED_POSTS
    assert "/agent-trajectory" in _IDEMPOTENT_PRIVILEGED_POSTS


@pytest.mark.asyncio
async def test_i4_native_client_retries_transient_claim_output_disconnect() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                500,
                json={"error": "native process channel failed: BrokenPipeError"},
            )
        return httpx.Response(200, json={"pending": True, "sequence": 7})

    transport = httpx.MockTransport(handler)
    client = NativeGuestClient(
        "http://127.0.0.1:9999",
        token="t" * 40,
        run_id="run-test",
        transport=transport,
    )
    try:
        res = await client._request_receipt(
            "/process/p1/claim-output",
            {"sequence": 7, "lease_id": "l1", "wait_seconds": 1},
        )
        assert res == {"pending": True, "sequence": 7}
        assert calls == 2
    finally:
        await client.http.aclose()


@pytest.mark.asyncio
async def test_i4_native_client_fails_closed_on_ended_session() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, json={"error": "Computer session has ended"})

    transport = httpx.MockTransport(handler)
    client = NativeGuestClient(
        "http://127.0.0.1:9999",
        token="t" * 40,
        run_id="run-test",
        transport=transport,
    )
    try:
        with pytest.raises(NativeGuestError, match="Computer session has ended"):
            await client._request_receipt(
                "/process/p1/claim-output",
                {"sequence": 7, "lease_id": "l1", "wait_seconds": 1},
            )
        assert calls == 1
    finally:
        await client.http.aclose()
