"""I-9: Model delivery reconciliation, observation start backfill, and Judge paging resilience."""

from __future__ import annotations

import json
import logging

import pytest

from harbor.agents.lifeworld.codecs import NativeObservationReader
from harbor.environments.lifeworld.judge_evidence import JudgeEvidence, READ
from harbor.environments.lifeworld.model_delivery import audit_delivery
from harbor.environments.lifeworld.verifier import RuntimeJudgeClient


def test_rate_limit_429_and_upstream_client_cancel_recovered_by_subsequent_success():
    rate_limited = {
        "request_id": "468a5170",
        "principal": "agent",
        "model": "deepseek-1017",
        "state": "failure",
        "started_at": 100.0,
        "finished_at": 110.0,
        "request_sha256": "hash-old",
        "error": {"type": "RateLimitError", "status_code": 429, "category": "vendor_rate_limit"},
    }
    cancelled = {
        "request_id": "ec136c82",
        "principal": "agent",
        "model": "deepseek-1017",
        "state": "cancelled",
        "delivery": "cancelled",
        "started_at": 111.0,
        "finished_at": 115.0,
        "request_sha256": "hash-cancel",
        "error": {"category": "client_cancelled", "stage": "upstream"},
    }
    later_ok = {
        "request_id": "2cde4078",
        "principal": "agent",
        "model": "deepseek-1017",
        "state": "success",
        "started_at": 120.0,
        "finished_at": 125.0,
        "request_sha256": "hash-new-context",
    }
    audit = audit_delivery([rate_limited, cancelled, later_ok])
    assert audit["unresolved"] == []
    proofs = {item["failed"]["request_id"]: item["proof"] for item in audit["recovered"]}
    assert proofs == {
        "468a5170": "subsequent_principal_success_after_rate_limit",
        "ec136c82": "superseded_by_subsequent_success",
    }

    # A 429 right as agent_timed_out ends the trial is also settled by agent_budget_ended.
    timeout_audit = audit_delivery([rate_limited], agent_timed_out=True)
    assert timeout_audit["unresolved"] == []
    assert len(timeout_audit["deadline_cancellations"]) == 1


def test_opencode_tool_completion_without_start_backfills_with_warning(tmp_path, caplog):
    reader = NativeObservationReader(tmp_path, "opencode")
    event = {
        "type": "message.part.updated",
        "properties": {
            "part": {
                "type": "tool",
                "callID": "call-fast-1",
                "tool": "bash",
                "state": {
                    "status": "completed",
                    "input": {"command": "ls"},
                    "output": "file.txt",
                },
            }
        },
    }
    with caplog.at_level(logging.WARNING):
        emitted = reader.opencode_event(event)
    assert [kind for kind, _ in emitted] == ["tool_call", "tool_result"]
    assert emitted[0][1]["call_id"] == "call-fast-1"
    assert emitted[0][1]["name"] == "shell"
    assert emitted[0][1]["start_event_backfilled"] is True
    assert emitted[1][1]["output"] == "file.txt"
    assert "Backfilling missing native tool start event" in caplog.text


def test_judge_evidence_adds_zero_cost_structured_index_with_valid_offsets():
    big_dict = {
        "emails": [{"subject": f"Thread {i}", "body": "X" * 2000} for i in range(10)],
        "receipts": {"order_1": "Y" * 10000, "order_2": "Z" * 10000},
    }
    pager = JudgeEvidence({"world": {"value": big_dict}}, inline_budget_bytes=512)
    meta = pager.public["world"]
    assert meta["storage"] == "paged_evidence"
    assert meta["index"]["kind"] == "object"
    sections = {s["key"]: s for s in meta["index"]["sections"]}
    assert "emails" in sections and sections["emails"]["items"] == 10
    assert "receipts" in sections and sections["receipts"]["fields"] == 2
    # Offset must point directly at the key inside pager.sources["world"].
    pos = sections["receipts"]["offset"]
    assert pager.sources["world"][pos : pos + 11] == '"receipts":'


def test_judge_in_context_nudge_preserves_reading_history_before_reset():
    fact = "padding\n" * 50000 + "KEY_FACT=APPROVED"
    evidence = {"ledger": {"value": fact, "evidence_class": "authoritative_world"}}
    item = {
        "id": "quality",
        "points": 1,
        "rubric": [{"id": "c1", "max_points": 1}],
        "evidence_truths": ["ledger"],
        "judge_context": {"task": {"task_id": "t1"}, "evidence": evidence},
    }
    requests = []

    def read(request, timeout, attempts):
        body = json.loads(request.data)
        requests.append(body)
        step = len(requests)
        if step == 1:
            return json.dumps(
                {
                    "id": "r1",
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "tc1",
                                        "type": "function",
                                        "function": {
                                            "name": READ,
                                            "arguments": json.dumps(
                                                {"key": "ledger", "offset": 0, "limit": 128}
                                            ),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                }
            ).encode()
        if step == 2:
            # Model returns prose without calling submit_judge_result -> triggers in-context nudge!
            return json.dumps(
                {
                    "id": "r2",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "Looks good!"},
                        }
                    ],
                }
            ).encode()
        # Step 3: MUST preserve prior tool reading history AND force submit_judge_result!
        assert any(m.get("role") == "tool" for m in body["messages"])
        assert body["tool_choice"] == {
            "type": "function",
            "function": {"name": "submit_judge_result"},
        }
        return json.dumps(
            {
                "id": "r3",
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "tc2",
                                    "type": "function",
                                    "function": {
                                        "name": "submit_judge_result",
                                        "arguments": json.dumps(
                                            {
                                                "criteria": [
                                                    {
                                                        "id": "c1",
                                                        "score": 1,
                                                        "reason": "Confirmed.",
                                                        "evidence_refs": ["ledger"],
                                                    }
                                                ],
                                                "overall_reason": "Confirmed.",
                                            }
                                        ),
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ).encode()

    client = RuntimeJudgeClient(
        {"model": "fixture", "protocol": "openai", "base_url": "http://fixture"},
        read_response=read,
    )
    res = client.judge(item=item, evidence={"ledger": fact})
    assert res["criteria"][0]["score"] == 1
    assert len(requests) == 3
    assert len(res["audit"]["evidence_reads"]) == 1
