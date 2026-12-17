"""v3.6 F-3: clients name the upstream model; the gateway routes the alias."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from lifeworld.model_service import auth
from lifeworld.model_service.configuration import visible_model_name
from tests.test_model_auth_cancellation import IDENTITY, events, runtime as auth_runtime


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    yield from auth_runtime.__wrapped__(tmp_path, monkeypatch)


def row(alias, provider_model):
    return {"model_name": alias, "litellm_params": {"model": provider_model}}


def test_visible_name_is_the_upstream_model_after_the_provider_prefix():
    assert visible_model_name(row("eval-alias", "custom_openai/example-model")) == "example-model"
    assert (
        visible_model_name(row("flash-alias", "custom_openai/flash-upstream"))
        == "flash-upstream"
    )
    assert visible_model_name(row("qwen3.8-flash", "openai/qwen3.8-flash")) == "qwen3.8-flash"
    assert visible_model_name(row("plain", "plain-upstream")) == "plain-upstream"


def _body(model):
    async def body():
        return {"model": model, "messages": []}

    return body


def test_visible_name_routes_as_the_bound_alias_and_evidence_keeps_the_alias(
    runtime, monkeypatch
):
    _, request, root = runtime
    alias = IDENTITY["model"]
    monkeypatch.setattr(auth, "_visible_name", lambda name: "example-model" if name == alias else None)
    request.scope = {}
    request.json = _body("example-model")
    result = asyncio.run(auth.authenticate(request, "fixture-only"))
    # LiteLLM reads the cached body after custom auth: it must carry the alias.
    keys, parsed = request.scope["parsed_body"]
    assert parsed["model"] == alias and "model" in keys
    assert request._json["model"] == alias
    assert result.models == [alias]
    rows = events(root)
    assert rows[0]["kind"] == "request" and rows[0]["raw"]["model"] == alias


def test_alias_itself_is_still_accepted(runtime, monkeypatch):
    _, request, _ = runtime
    monkeypatch.setattr(auth, "_visible_name", lambda name: "example-model")
    request.json = _body(IDENTITY["model"])
    asyncio.run(auth.authenticate(request, "fixture-only"))


@pytest.mark.parametrize("model", ["flash-upstream", "another-alias"])
def test_any_other_model_is_still_forbidden(runtime, monkeypatch, model):
    _, request, _ = runtime
    monkeypatch.setattr(auth, "_visible_name", lambda name: "example-model")
    request.json = _body(model)
    with pytest.raises(HTTPException) as error:
        asyncio.run(auth.authenticate(request, "fixture-only"))
    assert error.value.status_code == 403


def test_unknown_alias_has_no_visible_name(runtime):
    # No registry under the fixture state root: nothing but the alias passes.
    assert auth._visible_name("not-registered") is None


def test_rebind_tolerates_requests_without_an_asgi_scope():
    request = SimpleNamespace()
    auth._rebind_parsed_body(request, {"model": "a"})
    assert request._json == {"model": "a"}
