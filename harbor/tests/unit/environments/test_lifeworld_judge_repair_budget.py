"""Regressions for R184 invalid references and output growth past Trial time."""

import asyncio
from copy import deepcopy
import json

import pytest

from harbor.environments.lifeworld import verifier as module
from harbor.environments.lifeworld.verifier import RuntimeJudgeClient
from harbor.models.trial.outcome import ModelServiceFaultError
from harbor.utils import verification
from harbor.utils.evidence_executor import verifier_io


ITEM = {
    "id": "quality",
    "points": 1,
    "rubric": [{"id": "current", "max_points": 1}],
    "evidence_truths": ["application_reads"],
}
VALUE = {
    "criteria": [
        {
            "id": "current",
            "score": 0.5,
            "reason": "partial",
            "evidence_refs": ["application_reads"],
        }
    ],
    "overall_reason": "partial",
}


def response(arguments=None, *, truncated=False, tokens=200):
    return {
        "choices": [
            {
                "finish_reason": "length" if truncated else "tool_calls",
                "message": {
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "submit_judge_result",
                                "arguments": arguments or json.dumps(VALUE),
                            },
                        }
                    ]
                },
            }
        ],
        "usage": {"completion_tokens": tokens},
    }


def client(read, **kwargs):
    return RuntimeJudgeClient(
        {
            "protocol": "openai",
            "base_url": "https://judge.invalid",
            "model": "judge",
            "model_token_limits": {
                "context_window": 1048576,
                "max_output_tokens": 131072,
            },
        },
        read_response=read,
        **kwargs,
    )


@pytest.mark.parametrize("defect", ["reference", "json"])
def test_rejected_submission_gets_specific_repair_feedback(defect):
    invalid = deepcopy(VALUE)
    invalid["criteria"][0]["evidence_refs"] = ["applications.call_receipts"]
    arguments = (
        json.dumps(invalid) if defect == "reference" else json.dumps(VALUE) + "}"
    )
    requests = []

    def read(request, timeout, attempts):
        requests.append(json.loads(request.data))
        return json.dumps(
            response(arguments) if len(requests) == 1 else response()
        ).encode()

    result = client(read).judge(item=ITEM, evidence={"application_reads": []})
    assert result["criteria"][0]["score"] == 0.5
    assert len(requests) == 2
    schema = requests[0]["tools"][0]["function"]["parameters"]
    refs = schema["properties"]["criteria"]["items"]["properties"]["evidence_refs"]
    assert refs["items"]["enum"] == ["application_reads"]
    repair = requests[1]["messages"][0]["content"]
    if defect == "reference":
        assert 'unknown keys ["applications.call_receipts"]' in repair
        assert "not application paths or nested field names" in repair
    else:
        assert "Extra data at line 1, column" in repair


@pytest.mark.parametrize("protocol", ["anthropic", "openai", "responses"])
def test_malformed_argument_types_use_bounded_regeneration(protocol):
    calls = []

    def read(request, timeout, attempts):
        calls.append(request)
        arguments = None if len(calls) == 1 else json.dumps(VALUE)
        if protocol == "anthropic":
            payload = {
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "submit_judge_result",
                        "input": None if len(calls) == 1 else VALUE,
                    }
                ],
            }
        elif protocol == "responses":
            payload = {
                "status": "completed",
                "output": [
                    {
                        "type": "function_call",
                        "name": "submit_judge_result",
                        "arguments": arguments,
                    }
                ],
            }
        else:
            payload = response()
            payload["choices"][0]["message"]["tool_calls"][0]["function"][
                "arguments"
            ] = arguments
        return json.dumps(payload).encode()

    instance = client(read)
    instance.protocol = protocol
    result = instance.judge(item=ITEM, evidence={"application_reads": []})
    assert result["criteria"][0]["score"] == 0.5
    assert len(calls) == 2


def test_r184_expansion_respects_remaining_trial_time(monkeypatch):
    # R184 spent 56.5s on 8192 and 236.6s on 32768, then attempted
    # 131072 despite only ~221s left in the outer verification phase.
    now = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    requests = []

    def read(request, timeout, attempts):
        body = json.loads(request.data)
        requests.append((body, timeout))
        if len(requests) <= 2:
            now[0] += (56.5, 236.6)[len(requests) - 1]
            payload = response(truncated=True, tokens=body["max_completion_tokens"])
        else:
            now[0] += 40
            payload = response(tokens=5000)
        return json.dumps(payload).encode()

    result = client(read, deadline=514.3).judge(
        item=ITEM, evidence={"application_reads": []}
    )
    budgets = [body["max_completion_tokens"] for body, _ in requests]
    assert budgets[:2] == [8192, 32768]
    assert 0 < budgets[2] < 32768
    assert all(budget != 131072 for budget in budgets)
    assert (
        "previous generation exhausted its output capacity"
        in requests[2][0]["messages"][0]["content"]
    )
    assert result["criteria"][0]["score"] == 0.5
    audit = result["audit"]["completion_attempts"][-1]
    assert audit["remaining_sec"] == pytest.approx(221.2)
    assert audit["requested_output_budget"] == 32768


def test_format_retry_keeps_previously_needed_output_capacity(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    budgets = []

    def read(request, timeout, attempts):
        budget = json.loads(request.data)["max_completion_tokens"]
        budgets.append(budget)
        now[0] += 1
        payload = (
            response(truncated=True, tokens=budget)
            if len(budgets) == 1
            else response("[]", tokens=9000)
            if len(budgets) == 2
            else response()
        )
        return json.dumps(payload).encode()

    assert client(read).judge(item=ITEM, evidence={})["criteria"][0]["score"] == 0.5
    assert budgets == [8192, 32768, 32768]


def test_short_malformed_response_does_not_estimate_decoding_throughput(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    budgets = []

    def read(request, timeout, attempts):
        budgets.append(json.loads(request.data)["max_completion_tokens"])
        now[0] += 60
        return json.dumps(
            response("[]", tokens=2) if len(budgets) == 1 else response()
        ).encode()

    result = client(read).judge(item=ITEM, evidence={})
    assert result["criteria"][0]["score"] == 0.5
    assert budgets == [8192, 8192]


def test_expired_parent_never_opens_judge_socket(monkeypatch):
    monkeypatch.setattr(module.time, "monotonic", lambda: 20)
    with pytest.raises(ModelServiceFaultError, match="total evaluation deadline"):
        client(lambda *args: pytest.fail("expired request opened"), deadline=19).judge(
            item=ITEM, evidence={}
        )


@pytest.mark.asyncio
async def test_parent_budget_survives_evidence_executor_and_stays_isolated(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(verification.time, "monotonic", lambda: now[0])
    with verification.verification_budget(100):
        now[0] = 40
        deadline = await verifier_io(lambda: verification.judge_deadline(600))
        assert deadline == 97  # Remaining 60s reserves 5%, below 5s maximum.
        with verification.verification_budget(600):
            assert verification.judge_deadline(600) == 97
    assert verification.judge_deadline(600) == 635
    # Independent tasks cannot inherit a prior completed Trial's deadline.
    assert await asyncio.to_thread(verification.judge_deadline, 600) == 635
