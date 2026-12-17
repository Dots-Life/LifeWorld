"""Large evidence remains addressable without overflowing the model context."""

from copy import deepcopy
import json

import pytest

from harbor.environments.lifeworld.judge_evidence import JudgeEvidence, READ, SEARCH
from harbor.environments.lifeworld.verifier import RuntimeJudgeClient


def payload(protocol, name, arguments, identity="call-1"):
    if protocol == "openai":
        return {
            "id": identity,
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": identity,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ],
                    },
                }
            ],
        }
    if protocol == "anthropic":
        return {
            "id": identity,
            "stop_reason": "tool_use",
            "content": [
                {"type": "tool_use", "id": identity, "name": name, "input": arguments}
            ],
        }
    return {
        "id": identity,
        "status": "completed",
        "output": [
            {
                "type": "function_call",
                "call_id": identity,
                "name": name,
                "arguments": json.dumps(arguments),
            }
        ],
    }


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "responses"])
def test_real_reader_roundtrip_keeps_late_evidence_and_original_authority(protocol):
    fact = "old events\n" * 100000 + "DECISIVE RECEIPT: delivered"
    evidence = {"ledger": {"value": fact, "evidence_class": "authoritative_world"}}
    item = {
        "id": "quality",
        "points": 1,
        "rubric": [{"id": "delivery", "max_points": 1}],
        "evidence_truths": ["ledger"],
        "judge_context": {"task": {"task_id": "large"}, "evidence": evidence},
    }
    original = deepcopy(item)
    requests = []

    def read(request, timeout, attempts):
        body = json.loads(request.data)
        requests.append(body)
        assert len(request.data) < 30000
        if len(requests) == 1:
            return json.dumps(
                payload(
                    protocol,
                    SEARCH,
                    {"key": "ledger", "offset": 0, "query": "DECISIVE RECEIPT"},
                )
            ).encode()
        assert "DECISIVE RECEIPT: delivered" in json.dumps(body, ensure_ascii=False)
        result = {
            "criteria": [
                {
                    "id": "delivery",
                    "score": 1,
                    "reason": "The ledger confirms delivery.",
                    "evidence_refs": ["ledger"],
                }
            ],
            "overall_reason": "Delivery confirmed.",
        }
        return json.dumps(
            payload(protocol, "submit_judge_result", result, "final")
        ).encode()

    client = RuntimeJudgeClient(
        {"model": "fixture", "protocol": protocol, "base_url": "http://fixture"},
        read_response=read,
    )
    result = client.judge(item=item, evidence={"ledger": fact})
    assert item == original
    assert result["criteria"][0]["score"] == 1
    assert len(result["audit"]["evidence_reads"]) == 1
    assert (
        result["audit"]["evidence_reads"][0]["arguments"]["query"] == "DECISIVE RECEIPT"
    )


def test_reader_rejects_arbitrary_keys_and_reconstructs_every_character():
    evidence = {"ledger": {"value": "中文 ledger " * 1000}}
    pager = JudgeEvidence(evidence)
    assert "error" in pager.execute(
        READ, {"key": "/etc/passwd", "offset": 0, "limit": 100}
    )
    assert "error" in pager.execute(READ, {"key": "ledger", "offset": -1, "limit": 100})
    pages, offset = [], 0
    while offset is not None:
        page = pager.execute(READ, {"key": "ledger", "offset": offset, "limit": 500})
        pages.append(page["text"])
        offset = page["next_offset"]
    assert json.loads("".join(pages)) == evidence["ledger"]


def test_output_limit_obeys_declared_model_budget_and_rubrics_are_all_scored():
    requests = []

    def read(request, timeout, attempts):
        body = json.loads(request.data)
        requests.append(body)
        assert body["max_output_tokens"] <= 4096
        submitted = json.loads(body["input"][0]["content"])
        assert len(submitted["rubric"]) <= 4
        result = {
            "criteria": [
                {
                    "id": c["id"],
                    "score": c["max_points"],
                    "reason": "Matches.",
                    "evidence_refs": ["fact"],
                }
                for c in submitted["rubric"]
            ],
            "overall_reason": "Matches.",
        }
        return json.dumps(payload("responses", "submit_judge_result", result)).encode()

    client = RuntimeJudgeClient(
        {
            "model": "fixture",
            "protocol": "responses",
            "base_url": "http://fixture",
            "model_token_limits": json.dumps(
                {"context_window": 32768, "max_output_tokens": 4096}
            ),
        },
        read_response=read,
    )
    item = {
        "id": "quality",
        "points": 9,
        "rubric": [{"id": str(i), "max_points": 1} for i in range(9)],
        "evidence_truths": ["fact"],
    }
    result = client.judge(item=item, evidence={"fact": True})
    assert [c["id"] for c in result["criteria"]] == [str(i) for i in range(9)]
    assert len(requests) == 3


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "responses"])
def test_medium_evidence_is_delivered_in_full_with_declared_context(protocol):
    evidence = {"ledger": "中文 current facts " * 6000 + "DECISIVE RECEIPT"}
    requests = []

    def read(request, timeout, attempts):
        body = json.loads(request.data)
        requests.append(body)
        assert "DECISIVE RECEIPT" in json.dumps(body, ensure_ascii=False)
        assert READ not in json.dumps(body)
        result = {
            "criteria": [
                {
                    "id": "delivery",
                    "score": 1,
                    "reason": "Receipt present.",
                    "evidence_refs": ["ledger"],
                }
            ],
            "overall_reason": "Delivery confirmed.",
        }
        return json.dumps(payload(protocol, "submit_judge_result", result)).encode()

    client = RuntimeJudgeClient(
        {
            "model": "fixture",
            "protocol": protocol,
            "base_url": "http://fixture",
            "model_token_limits": json.dumps(
                {"context_window": 1048576, "max_output_tokens": 131072}
            ),
        },
        read_response=read,
    )
    item = {
        "id": "quality",
        "points": 1,
        "rubric": [{"id": "delivery", "max_points": 1}],
        "evidence_truths": ["ledger"],
    }
    result = client.judge(item=item, evidence=evidence)
    assert len(requests) == 1
    assert not result["audit"]["evidence_reads"]


def test_aggregate_budget_pages_many_small_sources_without_losing_originals():
    evidence = {str(i): {"value": "中" * 1000} for i in range(30)}
    pager = JudgeEvidence(evidence, inline_budget_bytes=10000)
    assert pager.paged
    assert len(json.dumps(pager.public, ensure_ascii=False).encode()) < 12000
    for key in pager.paged:
        assert (
            json.loads(
                pager.execute(READ, {"key": key, "offset": 0, "limit": 8192})["text"]
            )
            == evidence[key]
        )


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "responses"])
def test_repeated_or_invalid_reads_do_not_exhaust_budget_and_history_is_retained(
    protocol,
):
    pager = JudgeEvidence(
        {"ledger": {"value": "x" * 10000}},
        inline_budget_bytes=0,
        request_budget_bytes=1000000,
    )
    body = (
        {
            "messages": [
                {"role": "system", "content": "s"},
                {"role": "user", "content": "u"},
            ]
        }
        if protocol == "openai"
        else {
            "messages" if protocol == "anthropic" else "input": [
                {"role": "user", "content": "u"}
            ]
        }
    )
    for i in range(30):
        args = {"key": "ledger", "offset": 0, "limit": 100}
        assert pager.continue_reading(
            body, payload(protocol, READ, args, str(i)), protocol
        )
    assert pager.rounds == 1
    assert len(pager.turns) == 30
    assert pager.reads[0]["cached"] is False
    assert all(r["cached"] for r in pager.reads[1:])
    for i in range(30):
        assert pager.continue_reading(
            body, payload(protocol, READ, {}, str(i + 30)), protocol
        )
    assert pager.rounds == 1
    pager.reset()
    assert pager.rounds == 0
    assert not pager.seen
    assert pager.continue_reading(body, payload(protocol, READ, args, "new"), protocol)
    assert pager.rounds == 1
    assert pager.seen == {"ledger"}


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "responses"])
def test_history_eviction_keeps_complete_tool_exchanges(protocol):
    pager = JudgeEvidence(
        {"ledger": {"value": "x" * 10000}},
        inline_budget_bytes=0,
        request_budget_bytes=3000,
    )
    body = (
        {
            "messages": [
                {"role": "system", "content": "s"},
                {"role": "user", "content": "u"},
            ]
        }
        if protocol == "openai"
        else {
            "messages" if protocol == "anthropic" else "input": [
                {"role": "user", "content": "u"}
            ]
        }
    )
    for i in range(4):
        assert pager.continue_reading(
            body,
            payload(
                protocol,
                READ,
                {"key": "ledger", "offset": i * 1000, "limit": 1000},
                str(i),
            ),
            protocol,
        )
    assert len(pager.turns) < 4
    history = body["messages" if protocol != "responses" else "input"]
    assert history[0]["role"] == ("system" if protocol == "openai" else "user")
    exchanges = history[2 if protocol == "openai" else 1 :]
    assert len(exchanges) == len(pager.turns) * 2
    if protocol == "openai":
        assert exchanges[0]["tool_calls"][0]["id"] == exchanges[1]["tool_call_id"]
    elif protocol == "anthropic":
        assert (
            exchanges[0]["content"][0]["id"]
            == exchanges[1]["content"][0]["tool_use_id"]
        )
    else:
        assert exchanges[0]["call_id"] == exchanges[1]["call_id"]


def test_judge_may_score_relevant_fact_without_reading_every_paged_key():
    evidence = {str(i): "x" * 10000 for i in range(30)}
    evidence["receipt"] = True
    requests = []

    def read(request, timeout, attempts):
        requests.append(json.loads(request.data))
        result = {
            "criteria": [
                {
                    "id": "delivery",
                    "score": 1,
                    "reason": "Authoritative receipt is present.",
                    "evidence_refs": ["receipt"],
                }
            ],
            "overall_reason": "Delivered.",
        }
        return json.dumps(payload("openai", "submit_judge_result", result)).encode()

    client = RuntimeJudgeClient(
        {"model": "fixture", "protocol": "openai", "base_url": "http://fixture"},
        read_response=read,
    )
    item = {
        "id": "quality",
        "points": 1,
        "rubric": [{"id": "delivery", "max_points": 1}],
        "evidence_truths": list(evidence),
    }
    assert client.judge(item=item, evidence=evidence)["criteria"][0]["score"] == 1
    assert len(requests) == 1


def test_valid_detailed_reason_keeps_baseline_acceptance():
    def read(request, timeout, attempts):
        result = {
            "criteria": [
                {
                    "id": "delivery",
                    "score": 1,
                    "reason": "A grounded explanation. " * 60,
                    "evidence_refs": ["receipt"],
                }
            ],
            "overall_reason": "A detailed overall explanation. " * 100,
        }
        return json.dumps(payload("openai", "submit_judge_result", result)).encode()

    client = RuntimeJudgeClient(
        {"model": "fixture", "protocol": "openai", "base_url": "http://fixture"},
        read_response=read,
    )
    item = {
        "id": "quality",
        "points": 1,
        "rubric": [{"id": "delivery", "max_points": 1}],
        "evidence_truths": ["receipt"],
    }
    result = client.judge(item=item, evidence={"receipt": True})
    assert len(result["criteria"][0]["reason"]) > 1024
    assert len(result["overall_reason"]) > 2048


def test_declared_large_output_limit_does_not_force_unnecessary_paging():
    # deepseek-1017-nothink: 262144 context, 131072 max_output_tokens.
    # A ~110 KB evidence payload must stay inline instead of paging.
    evidence = {"calls": "event-record " * 9000 + "DECISIVE_MARKER"}
    requests = []

    def read(request, timeout, attempts):
        body = json.loads(request.data)
        requests.append(body)
        assert "DECISIVE_MARKER" in json.dumps(body, ensure_ascii=False)
        assert READ not in json.dumps(body)
        result = {
            "criteria": [
                {
                    "id": "delivery",
                    "score": 1,
                    "reason": "Inline evidence confirmed.",
                    "evidence_refs": ["calls"],
                }
            ],
            "overall_reason": "Confirmed.",
        }
        return json.dumps(payload("openai", "submit_judge_result", result)).encode()

    client = RuntimeJudgeClient(
        {
            "model": "fixture",
            "protocol": "openai",
            "base_url": "http://fixture",
            "model_token_limits": json.dumps(
                {"context_window": 262144, "max_output_tokens": 131072}
            ),
        },
        read_response=read,
    )
    item = {
        "id": "quality",
        "points": 1,
        "rubric": [{"id": "delivery", "max_points": 1}],
        "evidence_truths": ["calls"],
    }
    res = client.judge(item=item, evidence=evidence)
    assert res["criteria"][0]["score"] == 1
    assert len(requests) == 1


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "responses"])
def test_exhausted_read_budget_drops_reader_tools_and_forces_final_submission(protocol):
    from harbor.environments.lifeworld.judge_evidence import MAX_READ_ROUNDS

    evidence = {"ledger": "row " * 100000}
    seen_tools = []

    def read(request, timeout, attempts):
        body = json.loads(request.data)
        names = [
            (t.get("function") or {}).get("name") if protocol == "openai" else t.get("name")
            for t in body.get("tools", [])
        ]
        seen_tools.append(names)
        idx = len(seen_tools)
        if idx <= MAX_READ_ROUNDS:
            assert READ in names and SEARCH in names
            return json.dumps(
                payload(
                    protocol,
                    READ,
                    {"key": "ledger", "offset": (idx - 1) * 100, "limit": 100},
                    f"call-{idx}",
                )
            ).encode()
        # Final convergence round: reader tools removed, only submit_judge_result remains.
        assert names == ["submit_judge_result"]
        result = {
            "criteria": [
                {
                    "id": "delivery",
                    "score": 1,
                    "reason": "Converged after reading budget.",
                    "evidence_refs": ["ledger"],
                }
            ],
            "overall_reason": "Converged.",
        }
        return json.dumps(
            payload(protocol, "submit_judge_result", result, "final")
        ).encode()

    client = RuntimeJudgeClient(
        {"model": "fixture", "protocol": protocol, "base_url": "http://fixture"},
        read_response=read,
    )
    item = {
        "id": "quality",
        "points": 1,
        "rubric": [{"id": "delivery", "max_points": 1}],
        "evidence_truths": ["ledger"],
    }
    res = client.judge(item=item, evidence=evidence)
    assert res["criteria"][0]["score"] == 1
    assert len(seen_tools) == MAX_READ_ROUNDS + 1
