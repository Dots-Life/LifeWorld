"""I-7: Multi-Harness fault tolerance regression tests (openclaw, codex, opencode, dsh)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from harbor.agents.installed.base import AgentAPIError
from harbor.agents.lifeworld.configuration import opencode_config
from harbor.agents.lifeworld.native_profile import CODEX_PROFILE
from harbor.models.trial.outcome import (
    ModelServiceFaultError,
    WorldEngineFaultError,
    deterministic_model_failure,
    upstream_model_failure,
)
from harbor_cua.codex_server import CodexAppServerSession
from harbor_cua.native_rpc import NativeRequestRejected
from harbor_cua.opencode_recovery import OverflowRecovery, is_transient_opencode_error
from harbor_cua.persistent_session import PersistentRuntimeSession


class _DummyTransport:
    async def retain_message(self, message, label):
        return None

    async def finish_message(self, handle):
        return None


def test_codex_profile_sets_stream_timeout_and_retries():
    assert CODEX_PROFILE.provider_defaults["stream_idle_timeout_ms"] == 600000
    assert CODEX_PROFILE.provider_defaults["stream_max_retries"] >= 5
    assert CODEX_PROFILE.provider_defaults["request_max_retries"] >= 5


def test_opencode_config_raises_provider_timeout():
    cfg = opencode_config(
        "test-model",
        "http://127.0.0.1:19968",
        [],
        token_limits={"context_window": 200000, "max_output_tokens": 16384},
    )
    provider = next(iter(cfg["provider"].values()))
    assert provider["options"]["timeout"] == 900000


@pytest.mark.asyncio
async def test_openclaw_minus_32000_connect_timeout_is_retryable():
    session = PersistentRuntimeSession(
        _DummyTransport(),
        harness="openclaw",
        environment=object(),
        launch_file="/tmp/launch.json",
    )
    session.rpc.connect = AsyncMock()
    session.rpc.request = AsyncMock(
        side_effect=NativeRequestRejected(
            "gateway connect failed",
            details={"code": -32000, "message": "gateway request timeout for connect"},
        )
    )
    with pytest.raises(WorldEngineFaultError) as exc_info:
        await session.start()
    assert exc_info.value.failure.retryable is True
    assert exc_info.value.failure.code == "native_harness_startup_failed"


@pytest.mark.asyncio
async def test_codex_compaction_accepts_none_thread_id_and_calls_finish_current():
    session = CodexAppServerSession(
        _DummyTransport(),
        environment=object(),
        model="test-model",
        provider="desktop",
        cwd="/home/user/Documents",
    )
    session.session_id = "thread-1"
    session.compaction_timeout_sec = 2.0
    session.transient_retry_base_sec = 0.0

    finish_calls = 0

    async def fake_finish():
        nonlocal finish_calls
        finish_calls += 1

    events = iter(
        [
            {"method": "turn/started", "params": {"threadId": None, "turn": {"id": "ct-1"}}},
            {
                "method": "item/completed",
                "params": {"threadId": None, "turnId": "ct-1", "item": {"type": "contextCompaction"}},
            },
            {
                "method": "turn/completed",
                "params": {"threadId": "thread-1", "turn": {"id": "ct-1", "status": "completed"}},
            },
        ]
    )

    session.rpc.finish_current = fake_finish
    session.rpc.request = AsyncMock(side_effect=[{}, {"turn": {"id": "resume-1"}}])
    session.rpc.event = AsyncMock(side_effect=lambda: next(events))

    await session._compact_and_resume()
    assert finish_calls >= 5
    assert "ct-1" in session.owned_turns
    assert "resume-1" in session.owned_turns


@pytest.mark.asyncio
async def test_codex_compaction_timeout_raises_retryable_model_service_fault():
    session = CodexAppServerSession(
        _DummyTransport(),
        environment=object(),
        model="test-model",
        provider="desktop",
        cwd="/home/user/Documents",
    )
    session.session_id = "thread-1"
    session.compaction_timeout_sec = 0.05
    session.transient_retry_base_sec = 0.0
    session.rpc.finish_current = AsyncMock()
    session.rpc.request = AsyncMock(return_value={})

    async def hang_forever():
        await asyncio.sleep(10)

    session.rpc.event = hang_forever

    with pytest.raises(ModelServiceFaultError) as exc_info:
        await session._compact_and_resume()
    assert exc_info.value.failure.retryable is True
    assert exc_info.value.failure.code == "codex_compaction_timeout"
    assert not deterministic_model_failure(str(exc_info.value))


@pytest.mark.asyncio
async def test_codex_transient_stream_drop_resumes_in_turn():
    session = CodexAppServerSession(
        _DummyTransport(),
        environment=object(),
        model="test-model",
        provider="desktop",
        cwd="/home/user/Documents",
    )
    session.session_id = "thread-1"
    session.transient_retry_base_sec = 0.0
    session.owned_turns.add("turn-1")
    session.rpc.finish_current = AsyncMock()
    session.rpc.request = AsyncMock(return_value={"turn": {"id": "turn-2"}})

    events = iter(
        [
            {
                "method": "error",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "willRetry": False,
                    "error": {"message": "stream closed before response.completed"},
                },
            },
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "thread-1",
                    "turn": {
                        "id": "turn-1",
                        "status": "failed",
                        "error": {"message": "stream closed before response.completed"},
                    },
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-2",
                    "item": {"type": "agentMessage", "phase": "final_answer", "text": "Recovered!"},
                },
            },
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "thread-1",
                    "turn": {"id": "turn-2", "status": "completed"},
                },
            },
        ]
    )
    session.rpc.event = AsyncMock(side_effect=lambda: next(events))

    result = await session.execute_turn(None)
    assert result.message == "Recovered!"
    assert session.transient_recoveries == 1


def test_codex_transient_error_handles_dict_codex_error_info_without_type_error():
    assert CodexAppServerSession._transient_stream_error(
        {
            "message": "exceeded retry limit, last status: 429 Too Many Requests",
            "codexErrorInfo": {"responseTooManyFailedAttempts": {"httpStatusCode": 429}},
        }
    ) is True
    assert CodexAppServerSession._transient_stream_error(
        {"codexErrorInfo": "responseStreamDisconnected"}
    ) is True
    assert CodexAppServerSession._transient_stream_error(
        {"codexErrorInfo": {"other": {"httpStatusCode": 400}}, "message": "bad request"}
    ) is False


def test_opencode_transient_errors_raise_retryable_model_service_fault():
    rec = OverflowRecovery()
    timeout_err = {
        "name": "APIError",
        "data": {"message": "Provider response headers timed out after 300000ms"},
    }
    assert is_transient_opencode_error(timeout_err)
    with pytest.raises(ModelServiceFaultError) as exc_info:
        rec.overflow(timeout_err)
    assert exc_info.value.failure.retryable is True
    assert exc_info.value.failure.code == "opencode_model_transient_failed"

    with pytest.raises(ModelServiceFaultError) as exc_info2:
        rec.message({"id": "m1", "error": {"name": "APIError", "data": {"statusCode": 503}}})
    assert exc_info2.value.failure.retryable is True

    # Non-transient error still raises AgentAPIError.
    with pytest.raises(AgentAPIError):
        rec.overflow({"name": "ValidationError", "message": "bad schema"})


@pytest.mark.parametrize(
    "reason",
    [
        {"kind": "error", "error": {"code": "TIMEOUT", "message": "pi-ai stream idle timeout after 300000ms"}},
        'DSH native turn failed: {"kind": "error", "error": {"code": "UNKNOWN", "message": "pi-ai stream idle timeout after 300000ms"}}',
        "Codex native turn failed: stream closed before response.completed",
    ],
)
def test_dsh_and_stream_timeouts_classify_as_retryable_upstream_model_failure(reason):
    assert upstream_model_failure(reason) is True
    assert deterministic_model_failure(str(reason)) is False
