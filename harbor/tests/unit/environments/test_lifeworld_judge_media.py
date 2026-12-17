"""Unit transport fixtures: no model requests or autonomous scores are made."""

from lifeworld.actors import transport as judge_transport

import json
from copy import deepcopy
from hashlib import sha256
from io import BytesIO

import pytest
from PIL import Image

from harbor.environments.lifeworld.document_media import (
    MediaEvidenceUnavailable,
    build_visual_evidence,
)
from harbor.environments.lifeworld.judge_media import prepare_visual_context
from harbor.environments.lifeworld.record_contract import digest
from harbor.environments.lifeworld.verifier import (
    LifeWorldTaskVerifier,
    RuntimeJudgeClient,
)


def fixture():
    output = BytesIO()
    Image.new("RGB", (32, 24), "#2356bb").save(output, format="PNG")
    raw = output.getvalue()
    record = {
        "document_id": "doc-actual",
        "digest": "sha256:" + sha256(raw).hexdigest(),
        "owner_id": "resident",
        "app_id": "chat",
        "display_name": "report.png",
        "mime": "image/png",
    }
    bundle = build_visual_evidence(raw, record, {"extraction_status": "unsupported"})
    row = {
        "document_id": record["document_id"],
        "digest": record["digest"],
        "visual_media": json.dumps(bundle),
    }
    selector = {
        "source": {"kind": "files", "owner_id": "resident", "app_id": "chat"},
        "where": {"document_id": "doc-actual"},
        "reducer": "records",
        "field": ["document_id", "digest", "visual_media"],
        "at": "current",
    }
    provenance = {
        "owner_ref": "files:resident:chat",
        "source": deepcopy(selector["source"]),
        "resolved_where": deepcopy(selector["where"]),
        "field": selector["field"],
        "selected_values": [deepcopy(row)],
    }
    entry = {
        "value": [row],
        "evidence_class": "authoritative_world",
        "status": "extracted",
        "declaration": selector,
        "source": {
            "source": "engine_record_projection",
            "provenance": provenance,
            "taint": ["world"],
        },
    }
    # Match the actual verifier builder, including its normalized prose.
    # A hand-built context without this field missed a real base64 leak.
    from harbor.environments.lifeworld.verifier import _judge_declaration_semantics

    entry["semantic"] = _judge_declaration_semantics({"record": selector}, [row])
    context = {
        "context_version": "lifeworld.judge-context.v1",
        "task": {"task_id": "media-test"},
        "authority_model": {},
        "evidence": {"file": entry},
    }
    return context, selector, bundle


def item(context):
    return {
        "id": "report",
        "points": 1,
        "rubric": [
            {
                "id": "correct",
                "max_points": 1,
                "instruction": "Compare the submitted pixels.",
            }
        ],
        "judge_context": context,
        # Judge items declare the truths a criterion may cite (R137, 7ab05613b).
        "evidence_truths": ["file"],
    }


def response(protocol):
    result = {
        "criteria": [
            {
                "id": "correct",
                "reason": "Unit transport stub only",
                "evidence_refs": ["file"],
                "score": 1,
            }
        ],
        "overall_reason": "Unit fixture, not a model judgement",
    }
    if protocol == "anthropic":
        return {
            "id": "unit",
            "stop_reason": "tool_use",
            "content": [
                {
                    "type": "tool_use",
                    "id": "unit-call",
                    "name": "submit_judge_result",
                    "input": result,
                }
            ],
        }
    if protocol == "responses":
        return {
            "id": "unit",
            "status": "completed",
            "output": [
                {
                    "type": "function_call",
                    "id": "unit-call",
                    "call_id": "unit",
                    "name": "submit_judge_result",
                    "arguments": json.dumps(result),
                }
            ],
        }
    return {
        "id": "unit",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "unit-call",
                            "type": "function",
                            "function": {
                                "name": "submit_judge_result",
                                "arguments": json.dumps(result),
                            },
                        }
                    ],
                },
            }
        ],
    }


@pytest.mark.parametrize("protocol", ["openai", "anthropic", "responses"])
def test_trusted_pixels_become_protocol_image_blocks_without_text_base64(
    protocol, monkeypatch
):
    context, _selector, bundle = fixture()
    original = deepcopy(context)
    captured = []
    from lifeworld.actors import transport

    def read(request, timeout, attempts):
        captured.append(json.loads(request.data))
        return json.dumps(response(protocol)).encode()

    monkeypatch.setattr(transport, "read_response", read)
    client = RuntimeJudgeClient(
        {
            "protocol": protocol,
            "base_url": "http://unit.invalid",
            "model": "transport-stub",
            "model_capabilities": json.dumps({"supports_vision": True}),
        },
        read_response=judge_transport.read_response,
    )
    result = client.judge(item=item(context), evidence={})
    body = captured[0]
    content = (
        body["input"][0]["content"]
        if protocol == "responses"
        else body["messages"][-1]["content"]
    )
    assert isinstance(content, list)
    text = content[0]["text"]
    assert (
        "data:image" not in text
        and bundle["images"][0]["data_url"].split(",", 1)[1] not in text
    )
    if protocol == "openai":
        assert content[1]["image_url"]["url"] == bundle["images"][0]["data_url"]
    elif protocol == "responses":
        assert content[1]["image_url"] == bundle["images"][0]["data_url"]
    else:
        assert (
            content[1]["source"]["data"]
            == bundle["images"][0]["data_url"].split(",", 1)[1]
        )
    assert result["audit"]["visual_media"]["count"] == 1
    assert "data_url" not in json.dumps(result["audit"])
    assert context == original


def test_missing_explicit_capability_never_makes_model_request(monkeypatch):
    context, _selector, _bundle = fixture()
    from lifeworld.actors import transport

    monkeypatch.setattr(
        transport, "read_response", lambda *a: pytest.fail("No model request allowed")
    )
    client = RuntimeJudgeClient(
        {"protocol": "openai", "base_url": "http://unit.invalid", "model": "stub"},
        read_response=judge_transport.read_response,
    )
    with pytest.raises(MediaEvidenceUnavailable, match="capability_not_declared"):
        client.judge(item=item(context), evidence={})


@pytest.mark.parametrize(
    "config",
    [
        {"supports_vision": "true"},
        {"model_capabilities": '{"supports_vision":"true"}'},
        {"supports_vision": True, "model_capabilities": '{"supports_vision":false}'},
        {
            "supports_vision": True,
            "model_capabilities": '{"force_string_serializer":true}',
        },
    ],
)
def test_visual_configuration_is_typed_and_cannot_conflict(config):
    with pytest.raises(ValueError):
        RuntimeJudgeClient(
            dict(
                protocol="openai",
                base_url="http://unit.invalid",
                model="stub",
                **config,
            ),
            read_response=judge_transport.read_response,
        )


@pytest.mark.parametrize(
    "tamper", ["source", "owner", "digest", "document", "remote_url", "payload"]
)
def test_untrusted_or_mismatched_media_never_promoted(tamper):
    context, _selector, bundle = fixture()
    entry = context["evidence"]["file"]
    row = entry["value"][0]
    if tamper == "source":
        entry["source"]["source"] = "agent_claim"
    elif tamper == "owner":
        entry["declaration"]["source"]["owner_id"] = "other-person"
    elif tamper == "digest":
        row["digest"] = "sha256:" + "0" * 64
    elif tamper == "document":
        row["document_id"] = "doc-other"
    else:
        bundle["images"][0]["data_url"] = (
            "https://untrusted.invalid/a.png"
            if tamper == "remote_url"
            else "data:image/png;base64,eA=="
        )
        row["visual_media"] = json.dumps(bundle)
    with pytest.raises(MediaEvidenceUnavailable):
        prepare_visual_context(context, supports_vision=True, protocol="openai")


def test_agent_image_urls_remain_untrusted_text():
    context, _selector, _bundle = fixture()
    entry = context["evidence"]["file"]
    entry["declaration"] = {"source": {"kind": "package"}}
    entry["evidence_class"] = "agent_submission"
    _clean, images, audit = prepare_visual_context(
        context, supports_vision=True, protocol="openai"
    )
    assert images == [] and audit["count"] == 0


def test_dynamic_document_set_is_bound_to_engine_truth():
    context, _selector, _bundle = fixture()
    entry = context["evidence"]["file"]
    entry["declaration"]["where"] = {"document_id": {"one_of_truth": "sent_files"}}
    entry["source"]["provenance"]["resolved_where"] = {
        "document_id": {"one_of": ["doc-actual"]}
    }
    context["evidence"]["sent_files"] = {
        "value": ["doc-actual"],
        "evidence_class": "authoritative_world",
        "source": {"source": "engine_record_projection"},
    }
    assert (
        len(prepare_visual_context(context, supports_vision=True, protocol="openai")[1])
        == 1
    )
    context["evidence"]["sent_files"]["value"] = ["doc-not-delivered"]
    with pytest.raises(MediaEvidenceUnavailable, match="set_binding"):
        prepare_visual_context(context, supports_vision=True, protocol="openai")


def test_legal_unverifiable_image_yields_evidence_fault_and_no_score(
    tmp_path, monkeypatch
):
    context, selector, _bundle = fixture()
    entry = context["evidence"]["file"]
    evaluation = {
        "schema_id": "lifeworld.verifier-evaluation",
        "artifacts": [],
        "truths": [{"id": "file", "required": False, "record": selector}],
        "components": [
            {
                "id": "outcome",
                "description": "Outcome",
                "maximum": 1,
                "items": [
                    {
                        "id": "report",
                        "method": "llm_judge",
                        "points": 1,
                        "credit": "achievement",
                        "description": "Verify delivered report",
                        "when": {"literal": True},
                        "evidence_truths": ["file"],
                        "grounding_truths": ["file"],
                        "rubric": [
                            {
                                "id": "correct",
                                "max_points": 1,
                                "instruction": "Check report",
                            }
                        ],
                    }
                ],
            }
        ],
        "rules": [],
        "aggregation": {
            "component_method": "sum",
            "rule_order": "declared",
            "normalization": {"method": "divide", "divisor": 1, "clamp": [0, 1]},
            "outcome_components": ["outcome"],
            "success_items": [{"component": "outcome", "item": "report"}],
        },
    }
    evidence = {
        "task_id": "media-test",
        "calls": [],
        "world_handoff": "2026-11-02T10:00:00+08:00",
        "world_time": "2026-11-03T16:00:00+08:00",
        "elapsed_sec": 108000,
        "record_truths": {
            "schema_id": "lifeworld.record-truth-projection",
            "task_id": "media-test",
            "selection_digest": digest({"file": selector}),
            "values": {
                "file": {
                    "value": entry["value"],
                    "selector_digest": digest(selector),
                    "provenance": entry["source"]["provenance"],
                }
            },
        },
    }
    from lifeworld.actors import transport

    monkeypatch.setattr(
        transport,
        "read_response",
        lambda *a: pytest.fail("Unverified media must not reach a model"),
    )
    judge = RuntimeJudgeClient(
        {"protocol": "openai", "base_url": "http://unit.invalid", "model": "stub"},
        read_response=judge_transport.read_response,
    )
    rewards, card = LifeWorldTaskVerifier(
        task_id="media-test",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "input.json",
        judge=judge,
        task_instruction="Send a report.",
    ).evaluate()
    assert (
        rewards is None
        and card["status"] == "EVIDENCE_FAULTED"
        and card["task_success"] is None
    )


@pytest.mark.parametrize(
    "fields,reducer",
    [
        ("visual_media", "list"),
        (["visual_media"], "records"),
        (["document_id", "digest", "visual_media"], "list"),
    ],
)
def test_unbound_visual_scalar_is_an_evidence_fault(fields, reducer):
    context, _selector, _bundle = fixture()
    context["evidence"]["file"]["declaration"].update(field=fields, reducer=reducer)
    with pytest.raises(
        MediaEvidenceUnavailable, match="visual_files_source_not_verified"
    ):
        prepare_visual_context(context, supports_vision=True, protocol="openai")
