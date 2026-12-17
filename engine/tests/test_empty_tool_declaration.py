"""R191 I-32: Codex sends ``tools: []`` on tool-free turns; upstreams reject it."""

from lifeworld.model_service.callback import (
    normalize_provider_messages,
    omit_empty_tool_declaration,
    raise_compaction_output_budget,
)


def test_empty_tools_and_dependent_choice_are_omitted():
    data = {"model": "m", "input": [], "tools": [], "tool_choice": "auto", "parallel_tool_calls": True}
    assert omit_empty_tool_declaration(data) == ["tools", "tool_choice", "parallel_tool_calls"]
    assert data == {"model": "m", "input": []}


def test_declared_tools_are_never_rewritten():
    tools = [{"type": "function", "name": "read"}]
    data = {"tools": tools, "tool_choice": "auto"}
    assert omit_empty_tool_declaration(data) is None
    assert data == {"tools": tools, "tool_choice": "auto"}
    assert omit_empty_tool_declaration({"input": []}) is None


def test_provider_stage_hook_omits_tools_rematerialised_by_translation(monkeypatch):
    """R193c: Responses->Chat translation re-added tools=[] after the client hook."""
    import asyncio
    from lifeworld.model_service import callback

    recorded = []

    async def record(identity, kind, **fields):
        recorded.append((kind, fields))

    monkeypatch.setattr(callback, "_identity", lambda kwargs: {"model": "m", "request_id": "r"})
    monkeypatch.setattr(callback, "_record_async", record)
    monkeypatch.setattr(callback, "_request_limits", lambda: {})

    class Transport:
        def bind(self, **_):
            return object()

    import lifeworld.model_service.provider_transport as pt
    monkeypatch.setattr(pt, "provider_transport", Transport())
    hook = callback.ModelDump()
    kwargs = {"model": "custom_openai/x", "messages": [], "tools": [], "litellm_call_id": "c"}
    result = asyncio.run(hook.async_pre_call_deployment_hook(kwargs, "acompletion"))
    assert "tools" not in result and result["messages"] == []
    assert recorded and recorded[0][0] == "provider_request_normalized"
    assert kwargs["tools"] == []  # caller's dict is not mutated
    unchanged = {"model": "custom_openai/x", "messages": [], "tools": [{"type": "function"}]}
    assert asyncio.run(hook.async_pre_call_deployment_hook(unchanged, "acompletion")) is None


def test_normalize_provider_messages_rewrites_trailing_system_and_empty_text_parts():
    orig_msgs = [
        {"role": "system", "content": "leading system"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "text", "text": ""}], "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "system", "content": "trailing task reminder"},
    ]
    data = {"messages": orig_msgs}
    reasons = normalize_provider_messages(data)
    assert reasons == ["empty_text_parts_stripped", "non_leading_system_to_user"]
    assert data["messages"][0]["role"] == "system"
    assert "content" not in data["messages"][2] and data["messages"][2]["tool_calls"] == [{"id": "c1"}]
    assert data["messages"][4] == {"role": "user", "content": "trailing task reminder"}
    # Original caller messages are never mutated
    assert orig_msgs[2]["content"] == [{"type": "text", "text": ""}]
    assert orig_msgs[4]["role"] == "system"


def test_raise_compaction_output_budget_only_affects_compaction_turns():
    compact = {
        "max_tokens": 8192,
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "You are now acting as a compaction engine for this AI coding assistant. Condense..."}]}
        ],
    }
    res = raise_compaction_output_budget(compact, "HY4", floors={"HY4": 32768})
    assert res == {"max_tokens": {"requested": 8192, "raised": 32768}}
    assert compact["max_tokens"] == 32768
    normal = {"max_tokens": 8192, "messages": [{"role": "user", "content": "Hello"}]}
    assert raise_compaction_output_budget(normal, "HY4", floors={"HY4": 32768}) is None
    assert normal["max_tokens"] == 8192
