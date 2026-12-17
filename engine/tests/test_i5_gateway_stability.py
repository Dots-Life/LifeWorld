"""I-5: Gateway stability, TPM/RPM shared admission, spool skip cache, 503 retries & multimodal token counting."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from lifeworld.model_service import admission, dump, registry, spool, tune_limits
from lifeworld.model_service.configuration import model_digest


def test_litellm_token_counter_handles_anthropic_image_document_and_responses_blocks():
    from litellm.litellm_core_utils.token_counter import _count_content_list

    blocks = [
        {"type": "text", "text": "Inspect this screenshot"},
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
            },
        },
        {
            "type": "image",
            "source": {"type": "url", "url": "https://example.invalid/pic.png"},
        },
        {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQK" * 30},
        },
        {"type": "document", "source": {"type": "text", "data": "plain document text"}},
        {"type": "input_text", "text": "responses input"},
        {"type": "output_text", "text": "responses output"},
        {"type": "input_image"},
    ]
    tokens = _count_content_list(
        lambda s: max(1, len(s.split())),
        blocks,
        use_default_image_token_count=True,
        default_token_count=None,
    )
    assert isinstance(tokens, int) and tokens > 0


def test_litellm_retry_policy_maps_500_and_503_to_internal_server_error_retries():
    from litellm.exceptions import InternalServerError, ServiceUnavailableError
    from litellm.router_utils.get_retry_from_policy import (
        get_num_retries_from_retry_policy,
    )

    policy = {"InternalServerErrorRetries": 5, "BadRequestErrorRetries": 0}
    err_503 = ServiceUnavailableError(
        message='{"error":"request rejected"}',
        llm_provider="openai",
        model="gpt-5",
    )
    err_500 = InternalServerError(
        message="upstream internal error",
        llm_provider="openai",
        model="gpt-5",
    )
    assert get_num_retries_from_retry_policy(err_503, retry_policy=policy) == 5
    assert get_num_retries_from_retry_policy(err_500, retry_policy=policy) == 5


def test_spool_compaction_scanner_skips_caught_up_dirs_and_recompacts_on_write(tmp_path):
    root = tmp_path / "local"
    identity = {"trial": "t1", "principal": "agent", "model": "m1"}
    dump.register_identity(root, **identity)
    dump.append_event(root, identity, "abc123", "request", raw={"x": "A" * 1024}, route="/v1/messages")
    dump.append_event(root, identity, "abc123", "stream", data="chunk-1")

    scanner = spool.CompactionScanner(max_workers=2, max_dirs_per_pass=32, quiet_seconds=0.0)
    calls = 0
    real_archive = spool.archive_request

    def counted_archive(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_archive(*args, **kwargs)

    with patch.object(spool, "archive_request", side_effect=counted_archive):
        nbytes1, errs1 = scanner.scan_gateway(root)
        assert not errs1 and nbytes1 > 0 and calls == 1

        # Second pass on unchanged caught-up dir must skip in O(1) without calling archive_request.
        nbytes2, errs2 = scanner.scan_gateway(root)
        assert not errs2 and nbytes2 == 0 and calls == 1

        # Appending a late event bumps head.json mtime/size and triggers compaction again.
        dump.append_event(root, identity, "abc123", "success", usage={"input_tokens": 5, "output_tokens": 3})
        nbytes3, errs3 = scanner.scan_gateway(root)
        assert not errs3 and nbytes3 > 0 and calls == 2


@asynccontextmanager
async def _admission_server(tmp_path: Path, **kwargs):
    owner = admission.Admission(**kwargs)
    sock = tmp_path / "admission.sock"
    server = await asyncio.start_unix_server(owner.serve, path=sock)
    async with server:
        yield owner, sock


async def _req(sock: Path, model: str, principal: str = "agent", estimated_tokens: int = 0):
    reader, writer = await asyncio.open_unix_connection(sock)
    payload = {"model": model, "principal": principal}
    if estimated_tokens:
        payload["estimated_tokens"] = estimated_tokens
    writer.write(json.dumps(payload).encode() + b"\n")
    await writer.drain()
    return reader, writer


def test_admission_shared_tpm_bucket_reconcile_and_window_wakeup(tmp_path):
    async def scenario():
        # Two aliases share the same upstream API key quota_key ("key-a") with 100 TPM over a 0.25s window.
        quotas = {
            "m-fast": admission.QuotaSpec(quota_key="key-a", tpm=100, rpm=10),
            "m-slow": admission.QuotaSpec(quota_key="key-a", tpm=100, rpm=10),
        }
        async with _admission_server(
            tmp_path,
            limits={"m-fast": 4, "m-slow": 4},
            quotas=quotas,
            window_sec=0.25,
        ) as (owner, sock):
            r1, w1 = await _req(sock, "m-fast", estimated_tokens=80)
            assert json.loads(await asyncio.wait_for(r1.readline(), 2)) == {"status": "admitted"}

            # Second request on sibling alias sharing key-a needs 50 tokens (80+50 > 100): must wait!
            r2, w2 = await _req(sock, "m-slow", estimated_tokens=50)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(r2.readline(), 0.08)

            # Reconciling first request down to 30 actual tokens (30+50 <= 100) wakes r2 immediately!
            w1.write(json.dumps({"operation": "reconcile", "actual_tokens": 30}).encode() + b"\n")
            await w1.drain()
            assert json.loads(await asyncio.wait_for(r2.readline(), 1)) == {"status": "admitted"}

            # Third request needs 80 tokens (30+50+80 > 100): waits for 0.25s window slide, then wakes automatically!
            r3, w3 = await _req(sock, "m-fast", estimated_tokens=80)
            assert json.loads(await asyncio.wait_for(r3.readline(), 1.0)) == {"status": "admitted"}

            for w in (w1, w2, w3):
                w.close()
                await w.wait_closed()

    asyncio.run(scenario())


def test_tune_model_limits_updates_concurrency_quotas_and_refreshes_digest(tmp_path):
    reg_root = tmp_path / "registry"
    model = {
        "model_name": "claude-opus",
        "litellm_params": {
            "model": "anthropic/claude-opus-4-6",
            "api_key": "os.environ/ANTHROPIC_API_KEY",
            "max_parallel_requests": 8,
        },
        "model_info": {
            "max_input_tokens": 200000,
            "max_output_tokens": 32000,
            "supports_pdf_input": True,
            "supported_endpoints": ["/v1/messages"],
            "harness_capabilities": {
                "supports_vision": True,
                "send_reasoning_content": True,
                "force_string_serializer": False,
            },
        },
    }
    availability = {
        "claude-opus": {
            "digest": model_digest(model),
            "protocols": ["anthropic"],
            "unavailable_reason": None,
            "native_pdf": True,
        }
    }
    registry.initialize_registry(reg_root, [model], availability)
    before_digest = availability["claude-opus"]["digest"]

    res = tune_limits.tune_model_limits(
        reg_root,
        "claude-opus",
        max_parallel_requests=24,
        tpm=400000,
        rpm=60,
        quota_key="anthropic-main",
    )
    assert res["revision"] == 2
    assert res["version"] == 2
    assert res["max_parallel_requests"] == 24
    assert res["admission_quotas"] == {
        "tpm": 400000,
        "rpm": 60,
        "quota_key": "anthropic-main",
    }
    assert res["digest"] != before_digest

    snap = registry.read_registry(reg_root)
    assert snap["availability"]["claude-opus"]["digest"] == res["digest"]
    quotas = admission.model_quotas(snap["models"])
    assert quotas["claude-opus"] == admission.QuotaSpec(
        quota_key="anthropic-main", tpm=400000, rpm=60
    )
