"""Hosted search fails before provider admission; business functions stay intact."""

import asyncio
from copy import deepcopy

import pytest
from fastapi import HTTPException

from lifeworld.model_service.capabilities import (
    declared_tool_surface,
    validate_request_capabilities,
)
from lifeworld.model_service import auth, request_admission
from tests.test_model_auth_cancellation import events, runtime as auth_runtime


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    yield from auth_runtime.__wrapped__(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    "payload",
    [
        {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
        {"tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]},
        {"tools": [{"type": "web_search", "external_web_access": True}]},
        {"tools": [{"type": "web_search_preview"}]},
        {"web_search_options": {}},
        {"tool_choice": {"type": "web_search"}},
        {
            "tools": [
                {"type": "namespace", "name": "n", "tools": [{"type": "web_search"}]}
            ]
        },
    ],
)
def test_hosted_search_rejected_without_changing_request(payload):
    original = deepcopy(payload)
    with pytest.raises(HTTPException) as error:
        validate_request_capabilities(payload)
    assert error.value.status_code == 400
    assert error.value.detail["code"] == "unsupported_model_capability"
    assert payload == original


def test_function_names_and_historical_results_are_not_hosted_tools():
    payload = {
        "tools": [{"type": "function", "function": {"name": "web_search"}}],
        "messages": [{"role": "user", "content": "web_search_options"}],
        "input": [{"type": "web_search_call", "status": "completed"}],
        "web_search_options": None,
    }
    original = deepcopy(payload)
    validate_request_capabilities(payload)
    assert payload == original


@pytest.mark.parametrize(
    "route", ["/v1/messages", "/v1/responses", "/responses", "/v1/chat/completions"]
)
def test_rejection_has_terminal_evidence_and_never_admits(runtime, monkeypatch, route):
    _, request, root = runtime
    request.url.path = route

    async def body():
        return {"model": "fixture", "web_search_options": {}}

    async def forbidden(*_):
        pytest.fail("unsupported search reached provider admission")

    request.json = body
    monkeypatch.setattr(request_admission, "admit_request", forbidden)
    with pytest.raises(HTTPException):
        asyncio.run(auth.authenticate(request, "fixture-only"))
    rows = events(root)
    assert [row["kind"] for row in rows] == ["request", "failure"]
    assert rows[-1]["error"]["type"] == "unsupported_model_capability"
    assert rows[-1]["error"]["stage"] == "capability_validation"
    assert rows[0]["raw"]["web_search_options"] == {}


def test_tool_declarations_are_bounded_and_distinguish_namespaces():
    body = {
        "tools": [
            {"name": "Bash", "input_schema": {}},
            {"type": "function", "function": {"name": "other"}},
            {
                "type": "namespace",
                "name": "park",
                "tools": [{"type": "function", "name": "home"}],
            },
        ]
    }
    assert declared_tool_surface(body) == {
        "scope": "request_declaration",
        "tool_count": 3,
        "names": ["Bash", "other", "park.home"],
        "names_complete": True,
    }
    receipt = declared_tool_surface({"tools": [{"name": str(i)} for i in range(600)]})
    assert receipt["tool_count"] == 600 and len(receipt["names"]) == 512
    assert receipt["names_complete"] is False
