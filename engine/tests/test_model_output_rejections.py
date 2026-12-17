"""Model mistakes remain rejected outputs, with durable protocol evidence."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from lifeworld.model_service import callback, dump
from litellm.responses.litellm_completion_transformation.namespace_tools import (
    ModelOutputToolError,
)


IDENTITY = {
    "trial": "trial",
    "principal": "agent",
    "model": "model",
    "request_id": "abc",
}


def mapping():
    return {"declared_provider_names": ["inspect"], "provider_aliases": {}}


def make_rejection(mode, output=None):
    return ModelOutputToolError(
        code="undeclared_function",
        name="invented",
        namespace=None,
        mapping=mapping(),
        provider_output=deepcopy(output if output is not None else rejected_output()),
        response_mode=mode,
    )


def rejected_output(namespace=None):
    item = {
        "type": "function_call",
        "name": "invented",
        "arguments": '{"original":true}',
    }
    if namespace is not None:
        item["namespace"] = namespace
    return {"type": "response.output_item.added", "item": item}


@pytest.mark.parametrize("mode", ["stream", "non_stream"])
def test_callback_preserves_entire_rejected_provider_output(monkeypatch, mode):
    output = rejected_output()
    if mode == "non_stream":
        output = {
            "object": "response",
            "output": [output["item"]],
            "status": "completed",
            "extra": {"preserved": [1, 2]},
        }
    original = deepcopy(output)
    records = []

    async def record(identity, kind, **data):
        assert identity == IDENTITY
        records.append({"kind": kind, **deepcopy(data)})

    monkeypatch.setattr(callback, "_record_async", record)

    monkeypatch.setattr(callback, "_request_limits", lambda: {})

    async def run():
        user = SimpleNamespace(metadata={"lifeworld_dump": IDENTITY})
        error = make_rejection(mode, output)
        if mode == "non_stream":
            await callback.ModelDump().async_post_call_failure_hook({}, error, user)
        else:

            async def upstream():
                raise error
                yield  # pragma: no cover

            with pytest.raises(ModelOutputToolError):
                async for (
                    _
                ) in callback.ModelDump().async_post_call_streaming_iterator_hook(
                    user, upstream(), {}
                ):
                    pytest.fail("Rejected provider output reached the caller")

    asyncio.run(run())
    rejection = records[0]
    assert rejection["kind"] == "model_output_rejected"
    assert rejection["response_mode"] == mode
    assert rejection["provider_output"] == original == output
    assert rejection["mapping"]["declared_provider_names"] == ["inspect"]
    assert rejection["error"]["category"] == "model_output_tool_rejection"
    if mode == "stream":
        assert records[-1]["delivery"] == "failed"
        assert records[-1]["terminal"] is False
        assert records[-1]["error"] == rejection["error"]


@pytest.mark.parametrize("failure", ["evidence", "transport"])
def test_infrastructure_failures_are_not_model_rejections(monkeypatch, failure):
    records = []

    async def record(identity, kind, **data):
        if failure == "evidence" and kind == "model_output_rejected":
            raise OSError("Evidence write failed")
        records.append({"kind": kind, **data})

    monkeypatch.setattr(callback, "_record_async", record)

    async def run():
        async def upstream():
            if failure == "evidence":
                raise make_rejection("stream")
            raise ConnectionError("Provider stream interrupted")
            yield  # pragma: no cover

        with pytest.raises(OSError if failure == "evidence" else ConnectionError):
            async for _ in callback.ModelDump().async_post_call_streaming_iterator_hook(
                SimpleNamespace(metadata={"lifeworld_dump": IDENTITY}), upstream(), {}
            ):
                pytest.fail("Invalid output reached the caller")

    asyncio.run(run())
    assert [r["kind"] for r in records] == ["stream_closed"]
    assert records[0]["error"]["category"] == (
        "evidence_write_failed" if failure == "evidence" else "upstream_stream_failed"
    )


@pytest.mark.parametrize("mode", ["stream", "non_stream"])
def test_dump_keeps_rejection_after_framework_failure(tmp_path, mode):
    identity = {k: v for k, v in IDENTITY.items() if k != "request_id"}
    dump.register_identity(tmp_path, **identity)
    dump.append_event(
        tmp_path, identity, "abc", "request", raw={}, route="/v1/responses"
    )
    dump.append_event(
        tmp_path,
        identity,
        "abc",
        "provider_request",
        request={"tools": [{"type": "function", "name": "inspect"}]},
    )
    error = {
        "type": "ModelOutputToolError",
        "category": "model_output_tool_rejection",
        "code": "undeclared_function",
        "stage": "namespace",
        "name": "invented",
        "namespace": None,
    }
    usage = {
        "input_tokens": 10,
        "cache_read_tokens": 2,
        "cache_creation_tokens": 0,
        "output_tokens": 3,
    }
    if mode == "non_stream":
        dump.append_event(
            tmp_path, identity, "abc", "success", usage=usage, cost_usd=0.125
        )
    dump.append_event(
        tmp_path,
        identity,
        "abc",
        "model_output_rejected",
        response_mode=mode,
        error=error,
        provider_output=rejected_output(),
        mapping=mapping(),
    )
    if mode == "stream":
        dump.append_event(
            tmp_path,
            identity,
            "abc",
            "stream_closed",
            delivery="failed",
            terminal=False,
            error=error,
        )
    dump.append_event(
        tmp_path,
        identity,
        "abc",
        "failure",
        error={"type": "HTTPException", "status_code": 502},
    )
    (call,) = dump.iter_calls(tmp_path, "trial")
    assert call["state"] == "failure"
    assert call["error"] == error
    assert call["model_output_rejection"]["provider_output"] == rejected_output()
    assert call["usage"] == (usage if mode == "non_stream" else None)
    if mode == "non_stream":
        assert call["cost_usd"] == 0.125
    if mode == "non_stream":
        for independent_error in (
            {"type": "OSError"},
            {
                "type": "HTTPException",
                "status_code": 502,
                "category": "evidence_write_failed",
            },
            {
                "type": "HTTPException",
                "status_code": 502,
                "category": "upstream_stream_failed",
            },
            {"type": "HTTPException", "status_code": 502, "stage": "evidence"},
        ):
            dump.append_event(
                tmp_path, identity, "abc", "failure", error=independent_error
            )
            (call,) = dump.iter_calls(tmp_path, "trial")
            assert call["error"] == independent_error


@pytest.mark.parametrize("mode", ["stream", "non_stream"])
@pytest.mark.parametrize("principal", ["agent", "actor:person", "judge"])
def test_callback_dump_and_harbor_audit_pipeline(
    tmp_path, monkeypatch, mode, principal
):
    delivery = pytest.importorskip("harbor.environments.lifeworld.model_delivery")
    identity = {**IDENTITY, "principal": principal}
    scope = {k: v for k, v in identity.items() if k != "request_id"}
    dump.register_identity(tmp_path, **scope)
    dump.append_event(tmp_path, scope, "abc", "request", raw={}, route="/v1/responses")
    dump.append_event(
        tmp_path,
        scope,
        "abc",
        "provider_request",
        request={"tools": [{"type": "function", "name": "inspect"}]},
    )

    async def record(record_identity, kind, **data):
        assert record_identity == identity
        dump.append_event(tmp_path, scope, "abc", kind, **data)

    monkeypatch.setattr(callback, "_record_async", record)

    monkeypatch.setattr(callback, "_request_limits", lambda: {})

    async def run():
        user = SimpleNamespace(metadata={"lifeworld_dump": identity})
        if mode == "non_stream":
            output = {"object": "response", "output": [rejected_output()["item"]]}
            await callback.ModelDump().async_post_call_failure_hook(
                {}, make_rejection(mode, output), user
            )
        else:

            async def upstream():
                raise make_rejection(mode)
                yield  # pragma: no cover

            with pytest.raises(ModelOutputToolError):
                async for (
                    _
                ) in callback.ModelDump().async_post_call_streaming_iterator_hook(
                    user, upstream(), {}
                ):
                    pytest.fail("Rejected output was delivered")

    asyncio.run(run())
    (call,) = dump.iter_calls(tmp_path, "trial")
    receipt = delivery.delivery_receipt(call)
    audit = delivery.audit_delivery([receipt])
    assert call["state"] == "failure"
    assert call["usage"] is None
    assert receipt["model_output_rejection"]["code"] == "undeclared_function"
    assert audit["model_output_rejections"] == (
        [receipt] if principal == "agent" else []
    )
    assert audit["unresolved"] == ([] if principal == "agent" else [receipt])
    if mode == "non_stream":
        independent_error = {
            "type": "HTTPException",
            "status_code": 502,
            "category": "evidence_write_failed",
        }
        dump.append_event(tmp_path, scope, "abc", "failure", error=independent_error)
        (call,) = dump.iter_calls(tmp_path, "trial")
        receipt = delivery.delivery_receipt(call)
        audit = delivery.audit_delivery([receipt])
        assert call["error"] == independent_error
        assert audit["unresolved"] == [receipt]
        assert audit["model_output_rejections"] == []


def test_proxy_failure_hook_preserves_evidence_storage_failure(monkeypatch):
    import litellm
    from fastapi import HTTPException
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.common_utils.user_api_key_cache import UserApiKeyCache
    from litellm.proxy.utils import ProxyLogging

    async def record(identity, kind, **data):
        assert kind == "model_output_rejected"
        raise OSError("Injected storage failure")

    monkeypatch.setattr(callback, "_record_async", record)
    monkeypatch.setattr(litellm, "callbacks", [callback.ModelDump()])
    proxy = ProxyLogging(UserApiKeyCache())
    proxy.alert_types = []
    user = UserAPIKeyAuth(metadata={"lifeworld_dump": IDENTITY})
    response = asyncio.run(
        proxy.post_call_failure_hook({}, make_rejection("non_stream"), user)
    )
    assert isinstance(response, HTTPException)
    assert response.status_code == 503
    assert response.detail["type"] == "evidence_write_failed"


def test_cancellation_while_recording_rejection_remains_cancelled(monkeypatch):
    records = []

    async def record(identity, kind, **data):
        if kind == "model_output_rejected":
            raise asyncio.CancelledError
        records.append({"kind": kind, **data})

    monkeypatch.setattr(callback, "_record_async", record)

    async def run():
        async def upstream():
            raise make_rejection("stream")
            yield  # pragma: no cover

        with pytest.raises(asyncio.CancelledError):
            async for _ in callback.ModelDump().async_post_call_streaming_iterator_hook(
                SimpleNamespace(metadata={"lifeworld_dump": IDENTITY}), upstream(), {}
            ):
                pytest.fail("Rejected output reached the caller")

    asyncio.run(run())
    assert len(records) == 1
    assert records[0]["delivery"] == "cancelled"
    assert records[0]["error"] == {"category": "client_cancelled", "stage": "evidence"}
