from lifeworld.actors import transport as judge_transport
import json
from copy import deepcopy

import pytest

from harbor.environments.lifeworld import verifier as module
from harbor.environments.lifeworld.verifier import (
    RuntimeJudgeClient,
    TypedTruthResolver,
    _validate_judge_response,
)
from harbor.models.trial.outcome import ModelServiceFaultError

ITEM = {
    "id": "quality",
    "points": 1,
    "rubric": [{"id": "correct", "max_points": 1}],
    "evidence_truths": ["file"],
}
VALUE = {
    "criteria": [
        {
            "id": "correct",
            "score": 1,
            "reason": "evidence matches",
            "evidence_refs": ["file"],
        }
    ],
    "overall_reason": "confirmed",
}


def completed():
    return {
        "id": "resp-judge",
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "output": [
            {
                "type": "function_call",
                "name": "submit_judge_result",
                "status": "completed",
                "arguments": json.dumps(VALUE),
            }
        ],
        "usage": {"input_tokens": 20, "output_tokens": 10},
    }


@pytest.fixture
def transport(monkeypatch):
    payload = completed()
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(payload).encode()

    def open_request(request, timeout):
        requests.append(request)
        return Response()

    monkeypatch.setattr(module.urllib.request, "urlopen", open_request)
    return payload, requests


def judge():
    return RuntimeJudgeClient(
        {
            "protocol": "responses",
            "base_url": "https://gateway.invalid/v1",
            "model": "judge-model",
            "api_key": "judge-token",
        },
        read_response=judge_transport.read_response,
    )


def test_responses_judge_keeps_rubric_validation_and_audit(transport):
    _, requests = transport
    result = judge().judge(item=ITEM, evidence={"file": "example"})
    checked = _validate_judge_response(ITEM, result)
    assert checked["criteria"][0]["score"] == 1
    assert checked["audit"]["protocol"] == "responses"
    body = json.loads(requests[0].data)
    assert requests[0].full_url == "https://gateway.invalid/v1/responses"
    assert body["tool_choice"] == {"type": "function", "name": "submit_judge_result"}
    assert body["tools"][0]["strict"] is True
    assert body["store"] is False and body["parallel_tool_calls"] is False
    result["criteria"][0]["evidence_refs"] = ["fabricated"]
    with pytest.raises(ValueError, match="evidence refs"):
        _validate_judge_response(ITEM, result)


def test_judge_declares_complete_current_rubric_before_generation(transport):
    payload, requests = transport
    item = {
        **ITEM,
        "rubric": [
            {"id": "dates", "max_points": 0.5},
            {"id": "amounts", "max_points": 0.5},
        ],
    }
    two = {
        "criteria": [
            {"id": key, "score": 0.5, "reason": "checked", "evidence_refs": ["file"]}
            for key in ("dates", "amounts")
        ],
        "overall_reason": "confirmed",
    }
    payload["output"][0]["arguments"] = json.dumps(two)
    judge().judge(item=item, evidence={"file": "inline captured submission"})
    payload["output"][0]["arguments"] = json.dumps(VALUE)
    body = json.loads(requests[0].data)
    criteria = body["tools"][0]["parameters"]["properties"]["criteria"]
    assert criteria["minItems"] == criteria["maxItems"] == 2
    assert criteria["items"]["properties"]["id"]["enum"] == ["dates", "amounts"]
    assert criteria["items"]["properties"]["score"] == {
        "type": "number",
        "minimum": 0,
        "maximum": 0.5,
    }
    assert "give it score 0" in body["instructions"]
    assert "Inline strings in evidence" in body["instructions"]
    # Building one request cannot change the shared template or later requests.
    assert (
        "minItems"
        not in module._JUDGE_TOOL_SCHEMA["input_schema"]["properties"]["criteria"]
    )
    judge().judge(item=ITEM, evidence={"file": "another captured submission"})
    second = json.loads(requests[1].data)["tools"][0]["parameters"]
    assert second["properties"]["criteria"]["minItems"] == 1


def test_judge_receives_structured_task_and_evidence_authority(transport):
    _, requests = transport
    context = {
        "context_version": "lifeworld.judge-context.v1",
        "task": {
            "task_id": "visa",
            "instruction": "通常工资 21,800 元，另有 6,000 元奖金。",
        },
        "component": {"id": "requested_work", "description": "完成原始委托"},
        "scoring_item": {"id": "quality", "description": "核对材料说明"},
        "authority_model": {"authoritative_world": "facts"},
        "evidence": {
            "file": {
                "value": "submitted note",
                "evidence_class": "submitted_artifact",
                "source": {"taint": ["artifact"]},
            },
            "salary": {
                "value": 2180000,
                "evidence_class": "authoritative_world",
                "unit": "minor_currency_unit",
                "major_value": 21800,
            },
        },
    }
    item = {
        **ITEM,
        "evidence_truths": ["file", "salary"],
        "judge_context": context,
    }
    judge().judge(item=item, evidence={"file": "submitted note", "salary": 2180000})
    body = json.loads(requests[0].data)
    submitted = json.loads(body["input"][0]["content"])
    assert submitted["context"] == {
        key: value for key, value in context.items() if key != "evidence"
    }
    assert submitted["evidence"]["file"]["evidence_class"] == "submitted_artifact"
    assert submitted["evidence"]["salary"]["major_value"] == 21800


def chat_completed():
    return {
        "id": "chat-judge",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "submit_judge_result",
                                "arguments": json.dumps(VALUE),
                            },
                        }
                    ],
                },
            }
        ],
    }


def test_openai_judge_uses_the_same_strict_tool_contract(transport):
    payload, requests = transport
    payload.clear()
    payload.update(chat_completed())
    client = judge()
    client.protocol = "openai"
    result = client.judge(item=ITEM, evidence={"file": "example"})
    assert _validate_judge_response(ITEM, result)["criteria"][0]["score"] == 1
    body = json.loads(requests[0].data)
    assert body["tools"][0]["function"]["strict"] is True
    assert body["tool_choice"] == "auto"
    assert "response_format" not in body
    assert body["parallel_tool_calls"] is False
    assert "thinking" not in body


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "responses"])
def test_judge_can_explicitly_disable_thinking_without_changing_model(
    transport, protocol
):
    payload, requests = transport
    if protocol == "openai":
        payload.clear()
        payload.update(chat_completed())
    elif protocol == "anthropic":
        payload.clear()
        payload.update(
            id="msg-judge",
            stop_reason="tool_use",
            content=[
                {"type": "tool_use", "name": "submit_judge_result", "input": VALUE}
            ],
        )
    client = RuntimeJudgeClient(
        {
            "protocol": protocol,
            "base_url": "https://gateway.invalid",
            "model": "judge-model",
            "thinking": "disabled",
        },
        read_response=judge_transport.read_response,
    )
    result = client.judge(item=ITEM, evidence={"file": "example"})
    body = json.loads(requests[0].data)
    assert body["thinking"] == {"type": "disabled"}
    assert body["model"] == "judge-model"
    assert result["audit"]["thinking"] == "disabled"
    assert _validate_judge_response(ITEM, result)["criteria"][0]["score"] == 1


@pytest.mark.parametrize("value", ["enabled", "false", False, 0, {}])
def test_judge_rejects_unsupported_explicit_thinking_configuration(value):
    with pytest.raises(ValueError, match="Judge thinking"):
        RuntimeJudgeClient(
            {
                "protocol": "openai",
                "base_url": "https://gateway.invalid",
                "model": "judge-model",
                "thinking": value,
            },
            read_response=judge_transport.read_response,
        )


def test_disabled_thinking_never_salvages_malformed_judge_json(transport):
    payload, requests = transport
    payload.clear()
    payload.update(chat_completed())
    payload["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] += "}"
    client = RuntimeJudgeClient(
        {
            "protocol": "openai",
            "base_url": "https://gateway.invalid",
            "model": "judge-model",
            "thinking": "disabled",
        },
        read_response=judge_transport.read_response,
    )
    with pytest.raises(ModelServiceFaultError, match="malformed"):
        client.judge(item=ITEM, evidence={"file": "example"})
    assert len(requests) == module._JUDGE_GENERATION_ATTEMPTS
    assert all(json.loads(r.data)["thinking"] == {"type": "disabled"} for r in requests)


@pytest.mark.parametrize(
    "defect", ["truncated", "two_calls", "wrong_tool", "free_text"]
)
def test_openai_judge_does_not_salvage_incomplete_or_arbitrary_text(defect):
    payload = chat_completed()
    choice = payload["choices"][0]
    if defect == "truncated":
        choice["finish_reason"] = "length"
    elif defect == "two_calls":
        choice["message"]["tool_calls"] *= 2
    elif defect == "wrong_tool":
        choice["message"]["tool_calls"][0]["function"]["name"] = "other"
    else:
        choice["message"] = {"content": json.dumps(VALUE)}
    with pytest.raises(ValueError):
        module._extract_openai_judgement(payload)


@pytest.mark.parametrize("defect", ["two_calls", "wrong_tool", "free_text"])
def test_openai_auto_selection_keeps_client_fail_closed(transport, defect):
    payload, requests = transport
    payload.clear()
    payload.update(chat_completed())
    message = payload["choices"][0]["message"]
    if defect == "two_calls":
        message["tool_calls"] *= 2
    elif defect == "wrong_tool":
        message["tool_calls"][0]["function"]["name"] = "other"
    else:
        # Valid-looking JSON in prose is still not a rubric tool submission.
        payload["choices"][0]["message"] = {"content": json.dumps(VALUE)}
    client = judge()
    client.protocol = "openai"
    # Prose or a wrong call is never salvaged; the same judgement is
    # regenerated with the rejection explained, then fails as a model fault.
    with pytest.raises(ModelServiceFaultError, match="exactly once") as raised:
        client.judge(item=ITEM, evidence={"file": "example"})
    assert raised.value.failure.code == "judge_protocol_violation"
    assert raised.value.failure.retryable is True
    assert len(requests) == 3
    assert all(
        json.loads(request.data)["tool_choice"] == "auto" for request in requests
    )
    retry = json.loads(requests[1].data)["messages"][0]["content"]
    assert "did not call submit_judge_result exactly once" in retry


@pytest.mark.parametrize(
    "change",
    [
        {"status": "incomplete"},
        {"status": "cancelled"},
        {"error": {"code": "failure"}},
        {"incomplete_details": {"reason": "max_output_tokens"}},
        {"output": []},
        {"output": completed()["output"] * 2},
        {"output": [{"type": "function_call", "name": "other", "arguments": "{}"}]},
        {
            "output": [
                {"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}
            ]
        },
    ],
)
def test_responses_judge_rejects_invalid_result_without_retry(transport, change):
    payload, requests = transport
    payload.update(deepcopy(change))
    with pytest.raises((ValueError, ModelServiceFaultError)):
        judge().judge(item=ITEM, evidence={})
    # A missing or wrong tool submission is regenerated; a failed or refused
    # envelope is terminal. Output truncation has a separate budget retry.
    retry = "output" in change and not any(
        block.get("type") == "message" for block in change["output"]
    )
    assert len(requests) == (3 if retry else 1)


def test_responses_judge_retries_malformed_json_once(monkeypatch):
    valid = completed()
    invalid = deepcopy(valid)
    invalid["output"][0]["arguments"] = "[]"
    payloads = [invalid, valid]
    requests = []

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(self.payload).encode()

    def open_request(request, timeout):
        requests.append(request)
        return Response(payloads[len(requests) - 1])

    monkeypatch.setattr(module.urllib.request, "urlopen", open_request)
    result = judge().judge(item=ITEM, evidence={"file": "example"})
    assert _validate_judge_response(ITEM, result)["criteria"][0]["score"] == 1
    assert len(requests) == 2
    retry = json.loads(requests[1].data)
    assert "previous generation was rejected" in retry["instructions"]
    attempts = result["audit"]["completion_attempts"]
    assert attempts[0]["output_status"] == "invalid_json"
    assert attempts[1]["output_status"] == "accepted"


def test_responses_judge_fails_closed_after_malformed_retry(monkeypatch):
    invalid = completed()
    invalid["output"][0]["arguments"] = "[]"
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(invalid).encode()

    def open_request(request, timeout):
        requests.append(request)
        return Response()

    monkeypatch.setattr(module.urllib.request, "urlopen", open_request)
    with pytest.raises(ModelServiceFaultError, match="malformed tool arguments"):
        judge().judge(item=ITEM, evidence={"file": "example"})
    assert len(requests) == 3


def test_responses_actor_audit_is_not_classified_as_an_invalid_call(tmp_path):
    resolver = TypedTruthResolver(
        {
            "actors": {
                "interactions": [
                    {
                        "audit": {
                            "model_calls": [
                                {
                                    "provider": "agent-model-service",
                                    "protocol": "responses",
                                    "model": "actor-model",
                                }
                            ]
                        }
                    }
                ]
            }
        },
        tmp_path,
        tmp_path / "delivery",
    )
    value, audit = resolver._actor_ledger("actor_ledger.invalid_model_call_count")
    assert value == 0 and audit["model_call_count"] == 1


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "responses"])
def test_output_truncation_repeats_only_the_read_only_judgement_with_larger_budget(
    monkeypatch, protocol
):
    from lifeworld.actors import transport

    truncated = {
        "openai": {
            "id": "cut",
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {"reasoning_content": "analysis"},
                }
            ],
        },
        "anthropic": {"id": "cut", "stop_reason": "max_tokens", "content": []},
        "responses": {
            "id": "cut",
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
        },
    }[protocol]
    good = {
        "openai": chat_completed(),
        "anthropic": {
            "id": "done",
            "stop_reason": "tool_use",
            "content": [
                {"type": "tool_use", "name": "submit_judge_result", "input": VALUE}
            ],
        },
        "responses": completed(),
    }[protocol]
    requests = []

    def read(request, timeout, attempts):
        requests.append(json.loads(request.data))
        return json.dumps(truncated if len(requests) == 1 else good).encode()

    monkeypatch.setattr(transport, "read_response", read)
    client = judge()
    client.protocol = protocol
    result = client.judge(item=ITEM, evidence={"file": "unchanged"})
    assert _validate_judge_response(ITEM, result)["criteria"][0]["score"] == 1
    budget_key = {
        "openai": "max_completion_tokens",
        "anthropic": "max_tokens",
        "responses": "max_output_tokens",
    }[protocol]
    assert [r.pop(budget_key) for r in requests] == [8192, 32768]
    assert requests[0] == requests[1]
    assert [r["truncated"] for r in result["audit"]["completion_attempts"]] == [
        True,
        False,
    ]


def test_repeated_output_exhaustion_is_a_model_fault_without_score(monkeypatch):
    from lifeworld.actors import transport
    from harbor.models.trial.outcome import ModelServiceFaultError

    calls = []

    def read(request, timeout, attempts):
        calls.append(request)
        return json.dumps(
            {"choices": [{"finish_reason": "length", "message": {}}]}
        ).encode()

    monkeypatch.setattr(transport, "read_response", read)
    client = judge()
    client.protocol = "openai"
    with pytest.raises(ModelServiceFaultError, match="output budget"):
        client.judge(item=ITEM, evidence={})
    assert len(calls) == 4
    assert [json.loads(row.data)["max_completion_tokens"] for row in calls] == [
        8192,
        32768,
        32768,
        32768,
    ]


def test_judge_recovers_when_first_generation_writes_prose(monkeypatch):
    # R135: a thinking judge under tool_choice=auto sometimes wrote a valid
    # judgement as message text. That text is discarded; the regenerated
    # tool call is the only accepted result.
    prose = chat_completed()
    prose["choices"][0] = {
        "finish_reason": "stop",
        "message": {"content": json.dumps(VALUE), "tool_calls": None},
    }
    payloads = [prose, chat_completed()]
    requests = []

    from lifeworld.actors import transport

    def read(request, timeout, attempts):
        requests.append(json.loads(request.data))
        return json.dumps(payloads[len(requests) - 1]).encode()

    monkeypatch.setattr(transport, "read_response", read)
    client = judge()
    client.protocol = "openai"
    result = client.judge(item=ITEM, evidence={"file": "example"})
    assert _validate_judge_response(ITEM, result)["criteria"][0]["score"] == 1
    assert len(requests) == 2
    statuses = [row["output_status"] for row in result["audit"]["completion_attempts"]]
    assert statuses == ["protocol_violation", "accepted"]


def test_compiled_scenario_literal_is_design_not_executed_fact():
    context = module._judge_evidence_context(
        {"source_material": '{"listing_updates": {"101": "new.svg"}}'},
        [
            {
                "id": "source_material",
                "status": "extracted",
                "source_evidence": {"source": "expression", "taint": []},
            }
        ],
    )
    row = context["source_material"]
    assert row["evidence_class"] == "scenario_design"
    assert row["semantic"]["kind"] == "scenario_design"
    assert "not evidence" in row["semantic"]["assertion"]
    assert "scenario_design" in module._JUDGE_SYSTEM_PROMPT
    assert "Channel neutrality" in module._JUDGE_SYSTEM_PROMPT


def test_judge_regenerates_when_a_required_field_is_missing(monkeypatch):
    # R136: the judge omitted a required root field; the same read-only
    # judgement is regenerated instead of voiding the agent's Trial.
    missing = chat_completed()
    call = missing["choices"][0]["message"]["tool_calls"][0]["function"]
    call["arguments"] = json.dumps({"criteria": VALUE["criteria"]})
    payloads = [missing, chat_completed()]
    requests = []

    from lifeworld.actors import transport

    def read(request, timeout, attempts):
        requests.append(json.loads(request.data))
        return json.dumps(payloads[len(requests) - 1]).encode()

    monkeypatch.setattr(transport, "read_response", read)
    client = judge()
    client.protocol = "openai"
    result = client.judge(item=ITEM, evidence={"file": "example"})
    assert _validate_judge_response(ITEM, result)["criteria"][0]["score"] == 1
    assert len(requests) == 2
    statuses = [row["output_status"] for row in result["audit"]["completion_attempts"]]
    assert statuses == ["invalid_json", "accepted"]
