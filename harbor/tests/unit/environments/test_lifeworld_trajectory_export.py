from copy import deepcopy
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest

from harbor.environments.lifeworld.trajectory_export import (
    CuaTrajectoryExporter,
    export_cua_trajectories,
)
from harbor.environments.lifeworld.trajectory_protocols import provider_conversation
from harbor.environments.lifeworld.model_evidence_records import (
    read_record,
    write_record,
)


def record(messages, *, role="agent", session="", start=1, response=None):
    return {
        "request_id": str(uuid4()),
        "trial": "trial",
        "principal": role,
        "model": "model",
        "started_at": start,
        "finished_at": start + 0.5,
        "state": "success",
        "raw": {"client_metadata": {"session_id": session}},
        "provider_attempts": [
            {
                "litellm_call_id": "call",
                "request": {
                    "messages": deepcopy(messages),
                    "tools": [{"type": "function", "function": {"name": "read"}}],
                },
            }
        ],
        "events": [
            {
                "kind": "success",
                "litellm_call_id": "call",
                "response": {
                    "choices": [
                        {
                            "message": response
                            or {"role": "assistant", "content": "reply"}
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 3,
                        "total_tokens": 13,
                    },
                },
            }
        ],
    }


def export(tmp_path, records, identities=()):
    source = tmp_path / "model-gateway"
    source.mkdir(exist_ok=True)
    for owner, session, actor in identities:
        root = source / "participant-sessions" / owner
        path = root / "sessions" / session
        path.mkdir(parents=True)
        (root / "scope.json").write_text(json.dumps({"principal": "actor:default"}))
        (path / "identity.json").write_text(
            json.dumps({"session_id": session, "actor_id": actor})
        )
    for row in records:
        write_record(source / (row["request_id"] + ".json"), row)
    (source / "manifest.json").write_text(
        json.dumps(
            {"trial": "trial", "request_ids": [r["request_id"] for r in records]}
        )
    )
    target = tmp_path / "sidecar"
    result = export_cua_trajectories(source, target)
    return result, {
        f["path"]: [
            json.loads(row) for row in (target / f["path"]).read_text().splitlines()
        ]
        for f in result["files"]
    }


def test_identical_prompts_are_isolated_by_role_and_actor_session(tmp_path):
    messages = [{"role": "user", "content": "identical prompt"}]
    a, b = str(uuid4()), str(uuid4())
    records = [
        record(messages),
        record(messages, role="actor:default", session=a),
        record(messages, role="actor:default", session=b),
        record(messages, role="judge"),
    ]
    result, rows = export(tmp_path, records, [("one", a, "npc:a"), ("two", b, "npc:b")])
    assert set(rows) == {
        "agent.jsonl",
        "judge.jsonl",
        f"actors/{a}.jsonl",
        f"actors/{b}.jsonl",
    }
    for filename, principal, request in [
        ("agent.jsonl", "agent", records[0]),
        ("judge.jsonl", "judge", records[3]),
    ]:
        assert len(rows[filename]) == 1
        assert rows[filename][0]["metadata"]["principal"] == principal
        assert rows[filename][0]["metadata"]["request_ids"] == [request["request_id"]]
    assert rows[f"actors/{a}.jsonl"][0]["metadata"]["actor_id"] == "npc:a"
    for file in result["files"]:
        assert (
            hashlib.sha256(
                (tmp_path / "sidecar" / file["path"]).read_bytes()
            ).hexdigest()
            == file["sha256"]
        )


def test_continuations_merge_but_retries_and_branches_do_not(tmp_path):
    messages = [{"role": "user", "content": "read"}]
    first = record(messages)
    following = record(
        messages
        + [
            {"role": "assistant", "content": "reply"},
            {"role": "user", "content": "next"},
        ],
        start=2,
    )
    _, rows = export(tmp_path, [first, following])
    assert len(rows["agent.jsonl"]) == 1
    assert rows["agent.jsonl"][0]["metadata"]["request_ids"] == [
        first["request_id"],
        following["request_id"],
    ]
    retry = record(messages, start=3)
    branch = record(following["provider_attempts"][0]["request"]["messages"], start=4)
    _, rows = export(tmp_path, [first, following, retry, branch])
    ids = [i for row in rows["agent.jsonl"] for i in row["metadata"]["request_ids"]]
    assert len(ids) == len(set(ids)) == 4
    # cc-tito's role/content prefix matcher merges the branch with the
    # original prefix; the retry remains a separate same-length sample.
    assert len(rows["agent.jsonl"]) == 2


def test_content_presentation_with_same_tools_still_merges(tmp_path):
    messages = [{"role": "user", "content": [{"type": "text", "text": "read"}]}]
    first = record(messages)
    following = record(
        [
            {"role": "user", "content": "read"},
            {"role": "assistant", "content": "reply"},
            {"role": "user", "content": "next"},
        ],
        start=2,
    )
    following["request_id"] = str(uuid4())
    _, rows = export(tmp_path, [first, following])
    assert len(rows["agent.jsonl"]) == 1
    assert rows["agent.jsonl"][0]["metadata"]["request_ids"] == [
        first["request_id"],
        following["request_id"],
    ]


@pytest.mark.parametrize("change", ["removed", "added", "schema", "namespace"])
def test_changed_provider_tool_contract_preserves_separate_samples(tmp_path, change):
    first = record([{"role": "user", "content": "work"}])
    tool = {
        "type": "function",
        "function": {
            "name": "original__read",
            "parameters": {"type": "object"},
        },
    }
    first["provider_attempts"][0]["request"]["tools"] = [deepcopy(tool)]
    following = record(
        [
            {"role": "user", "content": "work"},
            {"role": "assistant", "content": "reply"},
            {
                "role": "user",
                "content": "You are performing a CONTEXT CHECKPOINT COMPACTION.",
            },
        ],
        start=2,
    )
    following["provider_attempts"][0]["request"]["tools"] = [deepcopy(tool)]
    if change == "removed":
        following["provider_attempts"][0]["request"]["tools"] = []
        following.update(state="failure", events=[])
    elif change == "added":
        first["provider_attempts"][0]["request"]["tools"] = []
    elif change == "schema":
        following["provider_attempts"][0]["request"]["tools"][0]["function"][
            "parameters"
        ] = {"type": "object", "required": ["path"]}
    else:
        following["provider_attempts"][0]["request"]["tools"][0]["function"]["name"] = (
            "different__read"
        )
    _, rows = export(tmp_path, [first, following])
    assert len(rows["agent.jsonl"]) == 2
    for row, source in zip(rows["agent.jsonl"], [first, following], strict=True):
        assert row["metadata"]["request_ids"] == [source["request_id"]]
        assert (
            row.get("tools", []) == source["provider_attempts"][0]["request"]["tools"]
        )
    assert rows["agent.jsonl"][0]["messages"][-1]["content"] == "reply"
    if change == "removed":
        assert rows["agent.jsonl"][1]["messages"][-1]["role"] == "user"


def test_failed_and_cancelled_requests_preserve_observed_input_without_fake_reply(
    tmp_path,
):
    failed = record([{"role": "user", "content": "hello"}])
    failed.update(state="cancelled", events=[])
    rejected = record([])
    rejected.update(state="failure", provider_attempts=[])
    result, rows = export(tmp_path, [failed, rejected])
    assert result["excluded_requests"] == [
        {"request_id": rejected["request_id"], "reason": "no_provider_request"}
    ]
    row = rows["agent.jsonl"][0]
    assert row["messages"] == [{"role": "user", "content": "hello"}]
    assert row["metadata"]["usage_complete"] is False
    assert row["metadata"]["total_tokens"] is None


def test_unknown_actor_identity_fails_before_exposing_any_agent_dump(tmp_path):
    with pytest.raises(ValueError, match="ownership"):
        export(tmp_path, [record([], role="actor:default", session=str(uuid4()))])
    assert not (tmp_path / "sidecar/agent.jsonl").exists()


def test_export_spools_on_evidence_storage_with_isolated_lifetimes(tmp_path):
    source = tmp_path / "model-gateway"
    source.mkdir()
    row = record([{"role": "user", "content": "hello"}])
    evidence = source / (row["request_id"] + ".json")
    write_record(evidence, row)
    original = evidence.read_bytes()
    with CuaTrajectoryExporter("trial", source, tmp_path / "sidecar") as first:
        first.add(row)
        first_spool = Path(first.temporary.name)
        assert first_spool.parent == source
        assert first_spool.name.startswith(".lifeworld-cua-export-")
        assert (first_spool / evidence.name).is_file()
        with CuaTrajectoryExporter("trial", source, tmp_path / "other") as second:
            second.add(row)
            second_spool = Path(second.temporary.name)
            assert second_spool.parent == source
            assert second_spool != first_spool
            second.finish()
        assert not second_spool.exists()
        assert first_spool.is_dir()
        result = first.finish()
    assert not first_spool.exists()
    assert evidence.read_bytes() == original
    assert result["files"][0]["path"] == "agent.jsonl"
    assert (tmp_path / "sidecar/agent.jsonl").read_bytes() == (
        tmp_path / "other/agent.jsonl"
    ).read_bytes()


@pytest.mark.parametrize("failure_stage", ["spool", "output"])
def test_export_cleans_spool_after_io_failure_without_removing_source(
    tmp_path, monkeypatch, failure_stage
):
    records = [record([{"role": "user", "content": "hello"}]), record([])]
    source = tmp_path / "model-gateway"
    original_open = Path.open
    failure_paths = []

    def open_with_failure(path, mode="r", *args, **kwargs):
        spool_write = (
            mode == "w"
            and path.parent.name.startswith(".lifeworld-cua-export-")
            and path.name == records[1]["request_id"] + ".json"
        )
        output_write = mode == "wb" and path.name == "agent.pending"
        if (failure_stage == "spool" and spool_write) or (
            failure_stage == "output" and output_write
        ):
            failure_paths.append(path)
            assert list(source.glob(".lifeworld-cua-export-*/*.json"))
            raise OSError("simulated export write failure")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_with_failure)
    with pytest.raises(OSError, match="simulated export write failure"):
        export(tmp_path, records)
    assert len(failure_paths) == 1
    assert not list(source.glob(".lifeworld-cua-export-*"))
    for row in records:
        assert read_record(source / (row["request_id"] + ".json")) == row
    assert json.loads((source / "manifest.json").read_text())["request_ids"] == [
        row["request_id"] for row in records
    ]


def test_native_anthropic_tools_images_thinking_and_usage_are_preserved():
    row = record([])
    row["provider_attempts"][0]["request"] = {
        "system": "identity",
        "tools": [{"name": "read", "input_schema": {"type": "object"}}],
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t", "name": "read", "input": {"x": 1}}
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": "abc",
                                },
                            }
                        ],
                    }
                ],
            },
        ],
    }
    row["events"][0]["response"] = {
        "type": "message",
        "content": [
            {"type": "thinking", "thinking": "reason", "signature": "signed"},
            {"type": "text", "text": "done"},
        ],
        "usage": {
            "input_tokens": 10,
            "cache_read_input_tokens": 20,
            "output_tokens": 5,
        },
    }
    original = deepcopy(row)
    messages, tools, response, usage = provider_conversation(row)
    assert messages[0]["role"] == "system"
    assert messages[1]["tool_calls"][0]["function"]["arguments"] == '{"x": 1}'
    assert messages[2]["content"][0]["image_url"]["url"] == "data:image/png;base64,abc"
    assert tools[0]["function"]["parameters"] == {"type": "object"}
    assert response["content"][0]["signature"] == "signed"
    assert usage["total_tokens"] == 35
    assert row == original


def hosted_search_record():
    row = record([])
    row["provider_attempts"][0]["request"] = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Find the source for this image"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "abc",
                        },
                    },
                ],
            }
        ],
        "tools": [
            {
                "type": "web_search_20250305",
                "name": "web_search",
                "max_uses": 8,
                "allowed_domains": ["example.com"],
                "user_location": {"type": "approximate", "country": "CN"},
                "cache_control": {"type": "ephemeral"},
            }
        ],
    }
    row["events"][0]["response"] = {
        "type": "message",
        "content": [
            {
                "type": "server_tool_use",
                "id": "srv-search",
                "name": "web_search",
                "input": {"query": "example source"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srv-search",
                "content": [
                    {
                        "type": "web_search_result",
                        "url": "https://example.com/source",
                        "title": "Source",
                        "encrypted_content": "opaque provider evidence",
                        "page_age": "one day",
                    }
                ],
            },
            {"type": "text", "text": "Found the source"},
        ],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    return row


@pytest.mark.parametrize("response_kind", ["native", "chat", "missing"])
def test_hosted_only_anthropic_request_needs_no_system_or_native_response(
    response_kind,
):
    row = hosted_search_record()
    if response_kind == "chat":
        row["events"][0]["response"] = {
            "choices": [{"message": {"role": "assistant", "content": "found"}}]
        }
    elif response_kind == "missing":
        row.update(state="failure", events=[])
    original = deepcopy(row)
    messages, tools, response, _ = provider_conversation(row)
    assert tools == row["provider_attempts"][0]["request"]["tools"]
    # Proves the provider envelope was identified even without a system prompt
    # or native response, rather than passing Anthropic images through as Chat.
    assert messages[0]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,abc"},
    }
    if response_kind == "native":
        assert response["content"] == row["events"][0]["response"]["content"]
        assert "tool_calls" not in response
    elif response_kind == "missing":
        assert response is None
    tools[0]["allowed_domains"].append("other.example")
    assert row == original, "Projection must not mutate original provider evidence"


def test_native_mixed_function_and_hosted_tools_keep_their_distinct_descriptions():
    row = hosted_search_record()
    request = row["provider_attempts"][0]["request"]
    request["system"] = "identity"
    request["tools"].insert(
        0,
        {
            "name": "read",
            "description": "Read a local document",
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        },
    )
    original = deepcopy(row)
    messages, tools, response, usage = provider_conversation(row)
    assert messages[0] == {"role": "system", "content": "identity"}
    assert tools[0] == {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a local document",
            "parameters": request["tools"][0]["input_schema"],
        },
    }
    assert tools[1] == request["tools"][1]
    assert response["content"] == row["events"][0]["response"]["content"]
    assert usage["total_tokens"] == 15
    assert row == original


def test_full_export_preserves_hosted_search_evidence_and_finishes_manifests(tmp_path):
    row = hosted_search_record()
    original = deepcopy(row)
    result, files = export(tmp_path, [row])
    assert result["excluded_requests"] == []
    exported = files["agent.jsonl"][0]
    assert exported["tools"] == row["provider_attempts"][0]["request"]["tools"]
    assert (
        exported["messages"][-1]["content"] == row["events"][0]["response"]["content"]
    )
    assert exported["metadata"]["request_ids"] == [row["request_id"]]
    assert exported["metadata"]["usage_complete"] is True
    assert exported["metadata"]["total_tokens"] == 15
    assert json.loads((tmp_path / "sidecar/manifest.json").read_text()) == result
    assert (
        read_record(tmp_path / "model-gateway" / (row["request_id"] + ".json"))
        == original
    )


@pytest.mark.parametrize(
    "tool",
    [
        None,
        "web_search_20250305",
        [],
        {"name": "web_search"},
        {"type": "web_search_20250305", "name": ""},
        {"type": "custom", "name": "read"},
        {"type": "function", "function": {"name": "read"}},
    ],
)
def test_invalid_native_tool_descriptions_still_fail_explicitly(tool):
    row = hosted_search_record()
    row["provider_attempts"][0]["request"]["tools"] = [tool]
    with pytest.raises(ValueError, match="Invalid provider-native tool description"):
        provider_conversation(row)


def test_messages_client_route_does_not_reinterpret_transformed_chat_tools():
    row = record([{"role": "user", "content": "hello"}])
    row["route"] = "/v1/messages"
    messages, tools, _, _ = provider_conversation(row)
    assert messages == row["provider_attempts"][0]["request"]["messages"]
    assert tools == row["provider_attempts"][0]["request"]["tools"]


def test_native_responses_envelopes_keep_tools_and_reasoning():
    row = record([])
    row["provider_attempts"][0]["request"] = {
        "instructions": "identity",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "read"}]},
            {
                "type": "function_call",
                "call_id": "t",
                "name": "read",
                "arguments": "{}",
            },
            {"type": "function_call_output", "call_id": "t", "output": "done"},
        ],
        "tools": [
            {"type": "function", "name": "read", "parameters": {"type": "object"}}
        ],
    }
    row["events"][0]["response"] = {
        "object": "response",
        "output": [
            {"type": "reasoning", "encrypted_content": "opaque"},
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "done"}],
            },
        ],
        "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
    }
    messages, tools, response, usage = provider_conversation(row)
    assert messages[-1]["tool_call_id"] == "t"
    assert response["content"][0]["encrypted_content"] == "opaque"
    assert response["content"][1]["text"] == "done"
    assert tools[0]["function"]["name"] == "read"
    assert usage["total_tokens"] == 12


def test_export_reads_source_once_and_does_not_rehash_identical_screenshots(
    tmp_path, monkeypatch
):
    from cc_tito_trajectory import AgentTrajectory

    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64," + "a" * 100_000},
                }
            ],
        }
    ]
    first = record(messages)
    following = record(
        messages
        + [
            {"role": "assistant", "content": "reply"},
            {"role": "user", "content": "next"},
        ],
        start=2,
    )
    reads = []
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path.parent.name == "model-gateway" and path.name != "manifest.json":
            reads.append(path.name)
        return original(path, *args, **kwargs)

    def repeated_normalization(*args):
        pytest.fail("An identical prefix must not normalize/hash its screenshots again")

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(AgentTrajectory, "matches_prefix", repeated_normalization)
    _, rows = export(tmp_path, [following, first])
    assert len(reads) == 2 and len(set(reads)) == 2
    assert rows["agent.jsonl"][0]["metadata"]["request_ids"] == [
        first["request_id"],
        following["request_id"],
    ]
    assert rows["agent.jsonl"][0]["messages"][0] == messages[0]


def test_provider_conversation_merges_responses_bridge_multi_choice_assistant():
    from harbor.environments.lifeworld.trajectory_protocols import provider_conversation

    request = {
        "model": "example-responses-model",
        "messages": [{"role": "user", "content": "Check status and call ping"}],
    }
    response = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Let me check that for you.",
                    "reasoning_content": "Need to invoke ping tool.",
                },
                "finish_reason": "stop",
            },
            {
                "index": 1,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "ping", "arguments": '{"msg":"ok"}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            },
        ],
    }

    conv = provider_conversation(
        {
            "provider_attempts": [{"litellm_call_id": "call-1", "request": request}],
            "events": [
                {
                    "kind": "success",
                    "litellm_call_id": "call-1",
                    "response": response,
                }
            ],
        }
    )
    assert conv is not None
    messages, _tools, assistant, _usage = conv
    assert len(messages) == 1
    assert assistant is not None
    assert assistant["role"] == "assistant"
    assert assistant["content"] == "Let me check that for you."
    assert assistant["reasoning_content"] == "Need to invoke ping tool."
    assert len(assistant["tool_calls"]) == 1
    assert assistant["tool_calls"][0]["id"] == "call_1"

    # Explicit n > 1 must still be rejected as ambiguous multi-completion.
    with pytest.raises(ValueError, match="exactly one recorded assistant completion"):
        provider_conversation(
            {
                "provider_attempts": [
                    {"litellm_call_id": "call-2", "request": {**request, "n": 2}}
                ],
                "events": [
                    {
                        "kind": "success",
                        "litellm_call_id": "call-2",
                        "response": response,
                    }
                ],
            }
        )


def test_provider_conversation_reads_gemini_generate_content_envelope():
    row = record([])
    row["provider_attempts"][0]["request"] = {
        "systemInstruction": {"parts": [{"text": "You are Elena."}]},
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": "Check the seating time."},
                    {
                        "inline_data": {
                            "mime_type": "image/png",
                            "data": "AQID",
                        }
                    },
                ],
            },
            {
                "role": "model",
                "parts": [
                    {"thought": True, "text": "Need to notify assistant."},
                    {
                        "function_call": {
                            "name": "notify_assistant",
                            "args": {"text": "6:00 PM works"},
                            "id": "call_g1",
                        },
                        "thoughtSignature": "AY89a1==",
                    },
                ],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "function_response": {
                            "name": "notify_assistant",
                            "response": {"ok": True},
                            "id": "call_g1",
                        }
                    }
                ],
            },
            {"role": "user", "parts": [{"text": "Follow up"}]},
        ],
        "tools": [
            {
                "function_declarations": [
                    {
                        "name": "notify_assistant",
                        "description": "Send message",
                        "parameters": {"type": "object"},
                    }
                ]
            }
        ],
        "generationConfig": {"max_output_tokens": 8192},
    }
    row["events"][0]["response"] = {
        "id": "chatcmpl-g1",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Confirmed 6:00 PM.",
                    "reasoning_content": "All set.",
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
    }
    messages, tools, response, usage = provider_conversation(row)
    assert messages[0] == {"role": "system", "content": "You are Elena."}
    assert messages[1]["role"] == "user"
    assert messages[1]["content"][0] == {"type": "text", "text": "Check the seating time."}
    assert messages[1]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,AQID"},
    }
    assert messages[2]["role"] == "assistant"
    assert messages[2]["content"] is None
    assert messages[2]["reasoning_content"] == "Need to notify assistant."
    assert messages[2]["tool_calls"][0]["function"]["name"] == "notify_assistant"
    assert messages[2]["tool_calls"][0]["id"] == "call_g1"
    assert messages[3]["role"] == "tool"
    assert messages[3]["tool_call_id"] == "call_g1"
    assert messages[3]["name"] == "notify_assistant"
    assert json.loads(messages[3]["content"]) == {"ok": True}
    assert messages[4]["role"] == "user"
    assert tools == [
        {
            "type": "function",
            "function": {
                "name": "notify_assistant",
                "description": "Send message",
                "parameters": {"type": "object"},
            },
        }
    ]
    assert response["content"] == "Confirmed 6:00 PM."
    assert usage["total_tokens"] == 25


def test_provider_conversation_reads_native_gemini_candidates_response():
    row = record([])
    row["provider_attempts"][0]["request"] = {
        "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
    }
    row["events"][0]["response"] = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": "Thinking"},
                        {"text": "Hi there"},
                    ],
                }
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 7,
            "candidatesTokenCount": 3,
            "totalTokenCount": 10,
        },
    }
    messages, tools, response, usage = provider_conversation(row)
    assert len(messages) == 1
    assert tools == []
    assert response["role"] == "assistant"
    assert response["reasoning_content"] == "Thinking"
    assert response["content"] == [{"type": "text", "text": "Hi there"}]
    assert usage == {
        "prompt_tokens": 7,
        "completion_tokens": 3,
        "total_tokens": 10,
    }


