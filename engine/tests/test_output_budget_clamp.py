"""v3.6 I-7: an upstream that rejects the output budget with a numeric bound.

R191: the MaaS deepseek-flash route briefly answered ``max_completion_tokens
... expected <= 12288, but got 32000`` while the model declared 131072. The
gateway learns the bound, answers the failed request with a retryable 503 and
clamps the client's resend on the request actually sent to the provider.
"""

import asyncio
from types import SimpleNamespace

import pytest

from lifeworld.model_service import callback


class BadRequest(Exception):
    status_code = 400


@pytest.fixture(autouse=True)
def clean_caps():
    callback.output_budget_caps.clear()
    yield
    callback.output_budget_caps.clear()


@pytest.mark.parametrize(
    "text, bound",
    [
        ("Invalid 'max_completion_tokens': expected <= 12288, but got 32000", 12288),
        ("max_tokens must be less than or equal to 8192", 8192),
        ("Range of max_tokens should be [1, 16384]; max_tokens maximum value is 16384", 16384),
        ("prompt is too long", None),
    ],
)
def test_bound_parsed_only_from_a_400_naming_an_output_field(text, bound):
    assert callback.output_budget_bound(BadRequest(text)) == bound
    server = BadRequest(text)
    server.status_code = 500
    assert callback.output_budget_bound(server) is None


def test_clamp_lowers_only_fields_above_the_learned_cap():
    callback.output_budget_caps["deepseek-flash"] = 12288
    data = {"max_completion_tokens": 32000, "max_tokens": 4096}
    assert callback.clamp_output_budget(data, "deepseek-flash") == {
        "max_completion_tokens": {"requested": 32000, "clamped": 12288}
    }
    assert data == {"max_completion_tokens": 12288, "max_tokens": 4096}
    assert callback.clamp_output_budget({"max_tokens": 32000}, "other-model") is None


def hooks(monkeypatch):
    recorded = []

    async def record(identity, kind, **fields):
        recorded.append((kind, fields))

    monkeypatch.setattr(callback, "_record_async", record)
    monkeypatch.setattr(callback, "_request_limits", lambda: {})
    monkeypatch.setattr(callback, "_identity", lambda kwargs: {"model": "deepseek-flash", "request_id": "r"})

    async def run(function, *args, **kwargs):
        return function(*args)

    monkeypatch.setattr(callback.dump_writer, "run", run)
    import lifeworld.model_service.provider_transport as transport

    monkeypatch.setattr(
        transport, "provider_transport", SimpleNamespace(bind=lambda **_: object())
    )
    return callback.ModelDump(), recorded


def test_failure_learns_bound_returns_retryable_503_and_resend_is_clamped(monkeypatch):
    hook, recorded = hooks(monkeypatch)
    user = SimpleNamespace(metadata={"lifeworld_dump": {"model": "deepseek-flash", "request_id": "r"}})
    error = BadRequest("max_completion_tokens: expected <= 12288, but got 32000")
    response = asyncio.run(
        hook.async_post_call_failure_hook({"litellm_call_id": "c1", "model": "deepseek-flash"}, error, user)
    )
    assert response.status_code == 503
    assert response.detail["type"] == "output_budget_clamped"
    assert ("output_budget_clamped", {"litellm_call_id": "c1", "learned_bound": 12288}) in recorded
    # The same bound again is an ordinary failure: never a resend loop.
    assert asyncio.run(
        hook.async_post_call_failure_hook({"litellm_call_id": "c2", "model": "deepseek-flash"}, error, user)
    ) is None

    resend = {"model": "custom_openai/x", "messages": [], "max_completion_tokens": 32000, "litellm_call_id": "c3"}
    sent = asyncio.run(hook.async_pre_call_deployment_hook(resend, "acompletion"))
    assert sent["max_completion_tokens"] == 12288
    assert resend["max_completion_tokens"] == 32000  # caller's request is not mutated
    assert recorded[-1][0] == "output_budget_clamped"


def test_requests_within_the_bound_pass_unchanged(monkeypatch):
    hook, _ = hooks(monkeypatch)
    callback.output_budget_caps["deepseek-flash"] = 12288
    kwargs = {"model": "custom_openai/x", "messages": [], "max_tokens": 1024}
    assert asyncio.run(hook.async_pre_call_deployment_hook(kwargs, "acompletion")) is None
