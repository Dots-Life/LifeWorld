"""Native clients use the selected model's explicit generation budget."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.agents.lifeworld.adapters import LifeWorldOpenCode
from harbor.agents.lifeworld.configuration import validate_token_limits
from harbor.agents.lifeworld.extended import LifeWorldDSH, LifeWorldOpenClaw
from harbor.agents.lifeworld.extended_configuration import (
    dsh_token_budget,
    native_token_budget,
    openclaw_token_budget,
    runtime_configuration,
)

LIMITS = {"context_window": 524288, "max_output_tokens": 131072}


def service(limits=LIMITS):
    return {
        "protocol": "anthropic",
        "base_url": "http://model.test/v1",
        "model": "reasoning-model",
        "api_key": "fixture-only",
        "model_token_limits": json.dumps(limits),
        "model_capabilities": json.dumps({"supports_vision": True}),
    }


@pytest.mark.parametrize(
    "limits",
    [
        {},
        {"context_window": 524288},
        {**LIMITS, "max_output_tokens": True},
        {**LIMITS, "max_output_tokens": 0},
        {**LIMITS, "max_output_tokens": 524288},
    ],
)
def test_missing_and_invalid_token_limits_fail_closed(limits):
    with pytest.raises(ValueError, match="native model token limits"):
        validate_token_limits(limits)


def test_opencode_model_binding_preserves_large_output_budget(tmp_path):
    agent = LifeWorldOpenCode(logs_dir=tmp_path, model_name="reasoning-model")
    without_limits = service()
    without_limits.pop("model_token_limits")
    agent.bind_model_service(without_limits)
    with pytest.raises(ValueError, match="native model token limits"):
        agent._native_config()
    agent.bind_model_service(service())
    config = agent._native_config()
    # v3.6 I-8: OpenCode compacts at limit.input - compaction.reserved, so a
    # turn of tool results or screenshots cannot jump past the upstream window.
    assert config["provider"]["local"]["models"]["reasoning-model"]["limit"] == {
        "context": 524288,
        "input": 524288 - 65536 - 65536,
        "output": 65536,
    }
    assert config["compaction"] == {"auto": True, "prune": True, "reserved": 98304}
    changed = {"context_window": 200000, "max_output_tokens": 16384}
    agent.bind_model_service(service(changed))
    assert (
        agent._native_config()["provider"]["local"]["models"]["reasoning-model"][
            "limit"
        ]["output"]
        == 16384
    )


@pytest.mark.parametrize("harness", ["openclaw", "dsh"])
def test_persistent_runtime_model_budget_is_not_truncated(harness):
    config = runtime_configuration(
        harness,
        model="reasoning-model",
        base_url="http://model.test/v1",
        cwd="/home/user/Documents",
        directory="/home/user/.config/assistant",
        servers=[],
        vision=True,
        gateway_token="fixture",
        system_instructions="fixture",
        context_window=LIMITS["context_window"],
        max_tokens=LIMITS["max_output_tokens"],
    )
    models = (
        config["models"]["providers"]["local"]["models"]
        if harness == "openclaw"
        else next(row for row in config if row["id"] == "model")["config"]["providers"][
            "local"
        ]["models"]
    )
    # The harness window is the input share: context - output - margin.
    budget = native_token_budget(
        **{
            "context_window": LIMITS["context_window"],
            "max_tokens": LIMITS["max_output_tokens"],
        }
    )
    assert budget["input_budget"] == 524288 - 131072 - 65536
    if harness == "openclaw":
        # OpenClaw: one turn's output is capped at 1/8 of the window and
        # compaction starts a quarter-window before the tool-loop guard.
        claw = openclaw_token_budget(LIMITS["context_window"], LIMITS["max_output_tokens"])
        assert claw["max_output_tokens"] == 65536
        assert models[0]["maxTokens"] == 65536
        # The tool-loop guard reads contextWindow; compaction/pruning read
        # contextTokens (v3.6 I-8).
        assert models[0]["contextTokens"] == 524288 - 65536 - 65536
        assert models[0]["contextWindow"] == claw["guard_window"] == 524288 - 65536 - 16384
        assert (
            models[0]["contextTokens"] + models[0]["maxTokens"] + claw["safety_margin"]
            == LIMITS["context_window"]
        )
        defaults = config["agents"]["defaults"]
        # pi-ai sends min(model.maxTokens, 32000) unless params carry it.
        assert defaults["models"]["local/reasoning-model"] == {
            "params": {"maxTokens": 65536}
        }
        assert defaults["compaction"] == {
            "reserveTokensFloor": claw["compaction_reserve"]
        }
        assert claw["compaction_reserve"] == models[0]["contextTokens"] // 4
        assert defaults["contextPruning"]["mode"] == "cache-ttl"
        assert defaults["contextPruning"]["keepLastAssistants"] == 4
        return
    dsh = dsh_token_budget(LIMITS["context_window"], LIMITS["max_output_tokens"])
    assert dsh["max_output_tokens"] == 65536
    assert models[0]["contextWindow"] == dsh["input_budget"] == 524288 - 65536 - 65536
    assert models[0]["maxTokens"] == dsh["max_output_tokens"] == 65536
    assert (
        models[0]["contextWindow"] + models[0]["maxTokens"] + dsh["safety_margin"]
        == LIMITS["context_window"]
    )


def test_dsh_window_is_not_halved_by_output_reservation():
    # deepseek-1017: 262144 context, 131072 declared output. The old window
    # (98304) with maxTokens=131072 clamped per-turn max_tokens down to ~1.4k
    # before DSH compaction triggered, aborting mid-document with max-tokens.
    dsh = dsh_token_budget(262144, 131072)
    assert dsh["max_output_tokens"] == 32768
    assert dsh["declared_max_output_tokens"] == 131072
    assert dsh["input_budget"] == 262144 - 32768 - 32768 == 196608
    # 20% headroom above DSH's 80% compaction threshold always exceeds maxTokens.
    assert dsh["input_budget"] - int(dsh["input_budget"] * 0.8) > dsh["max_output_tokens"]
    # Small declared output limits are preserved verbatim.
    small = dsh_token_budget(131072, 8192)
    assert small["max_output_tokens"] == 8192
    assert small["input_budget"] == 131072 - 8192 - 16384
    config = runtime_configuration(
        "dsh", model="deepseek-1017", base_url="http://gw/v1",
        cwd="/home/user", directory="/home/user/.dsh", servers=[], vision=True,
        gateway_token="t", system_instructions="", context_window=262144, max_tokens=131072,
    )
    model = next(row for row in config if row["id"] == "model")["config"]["providers"]["local"]["models"][0]
    assert model["contextWindow"] == 196608 and model["maxTokens"] == 32768


def test_openclaw_qwen_window_is_not_halved_by_output_reservation():
    # qwen3.8-flash: 262144 context, 131072 declared output. The old window
    # (98304) tripped OpenClaw's tool-loop guard at 53k-128k real tokens.
    claw = openclaw_token_budget(262144, 131072)
    assert claw["max_output_tokens"] == 32768
    assert claw["declared_max_output_tokens"] == 131072
    assert claw["input_budget"] == 262144 - 32768 - 32768 == 196608
    assert claw["input_budget"] > 2 * native_token_budget(262144, 131072)["input_budget"] - 1
    assert claw["compaction_reserve"] == 49152


def test_openclaw_small_declared_output_is_kept():
    claw = openclaw_token_budget(131072, 8192)
    assert claw["max_output_tokens"] == 8192


@pytest.mark.parametrize(
    ("context_window", "max_tokens"), [(150000, 131072), (40000, 32000)]
)
def test_window_without_input_room_after_output_reservation_fails_closed(
    context_window, max_tokens
):
    with pytest.raises(ValueError, match="too little input budget"):
        native_token_budget(context_window, max_tokens)


@pytest.mark.parametrize("profile", [LifeWorldOpenClaw, LifeWorldDSH])
@pytest.mark.parametrize(
    "overrides",
    [{"max_tokens": 262144}, {"context_window": 1048576}, {"context_window": 65536}],
)
async def test_native_profile_rejects_overrides_outside_selected_model(
    tmp_path, profile, overrides
):
    agent = profile(
        logs_dir=tmp_path,
        model_name="reasoning-model",
        working_directory="/home/user/Documents",
        config_directory="/home/user/.config/assistant",
        **overrides,
    )
    agent.bind_model_service(service())
    environment = SimpleNamespace(
        default_user="user",
        open_native_process=AsyncMock(),
        complete_native_bootstrap=AsyncMock(),
        guest_model_base_url=lambda value: value,
    )
    with pytest.raises(ValueError, match="exceed the declared token limits"):
        await agent.setup(environment)
    environment.open_native_process.assert_not_awaited()


def _openclaw_guard_trips(context_window_tokens, screenshots, text_chars=40000):
    """OpenClaw 2026.4.15 tool-result-context-guard: tool-result chars count
    twice, each image block 8000 chars; threshold is window * 4 * 0.9."""
    estimate = text_chars + screenshots * 8000 * 2
    return estimate > int(context_window_tokens * 4 * 0.9)


def test_openclaw_guard_window_admits_more_screenshots_than_compaction_budget():
    # R195: qwen3.8-flash + openclaw tripped the guard with ~80 screenshots in
    # the tool loop while the real request was 90k-126k tokens (r219, r229).
    claw = openclaw_token_budget(262144, 131072)
    assert claw["guard_window"] == 262144 - 32768 - 8192 == 221184
    assert claw["guard_window"] > claw["input_budget"]
    assert _openclaw_guard_trips(196608, 46)  # old window: guard at ~44 images
    assert not _openclaw_guard_trips(claw["guard_window"], 46)
    # The guard window never exceeds the model window less this turn's output.
    assert claw["guard_window"] + claw["max_output_tokens"] < 262144


def test_openclaw_prunes_old_screenshots_after_the_first_attempt(tmp_path):
    from harbor.agents.lifeworld.extended_configuration import runtime_configuration

    config = runtime_configuration(
        "openclaw", model="qwen3.8-flash", base_url="http://gw/v1",
        cwd="/home/user", directory="/home/user/.openclaw", servers=[], vision=True,
        gateway_token="t", system_instructions="", context_window=262144, max_tokens=131072,
    )
    pruning = config["agents"]["defaults"]["contextPruning"]
    # OpenClaw only prunes for mode "cache-ttl" and a positive TTL.
    assert pruning["mode"] == "cache-ttl" and pruning["ttl"] == "1ms"
    assert 0 < pruning["softTrimRatio"] < pruning["hardClearRatio"] <= 1
    model = config["models"]["providers"]["local"]["models"][0]
    assert model["contextTokens"] == 196608 and model["contextWindow"] == 221184


def test_opencode_compacts_before_a_turn_can_exceed_the_upstream_window():
    from harbor_cua.model_budget import opencode_token_budget

    # ep2 / sft_teacher_final: 524288 window; R195 requests reached 571k-747k.
    budget = opencode_token_budget(524288, 131072)
    usable = budget["input_limit"] - budget["compaction_reserved"]
    assert usable == 294912
    # A turn adding a quarter of the input budget still fits upstream.
    assert usable + budget["compaction_reserved"] + budget["max_output_tokens"] < 524288


# v3.6 I-8 (R197d): OpenCode 1.18.31 sends its history summarizer every
# reasoning part verbatim. Two Trials compacted at ~277k/~280k request tokens
# and the summary requests were 1.83M / 4.06M chars (1,174,299 tokens, 94%
# reasoning) against a 524288 window.

_PLUGIN = (
    Path(__file__).parents[4]
    / "packages/harbor-cua/src/harbor_cua/opencode_compaction_plugin.mjs"
)


def _run_plugin(script):
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("requires node")
    program = (
        "import { pathToFileURL } from 'node:url';\n"
        f"const plugin = await import(pathToFileURL({json.dumps(str(_PLUGIN))}).href);\n"
        # Assistant turns: reasoning, a reply and a long tool result.
        "const history = (sizes, session = 'ses_a') => [\n"
        "  {info: {role: 'user', sessionID: session}, parts: [{type: 'text', text: 'task'}]},\n"
        "  ...sizes.map((size, i) => ({info: {role: 'assistant', sessionID: session}, parts: [\n"
        "    {type: 'reasoning', text: `r${i}:` + 'x'.repeat(size)},\n"
        "    {type: 'text', text: `reply ${i}`},\n"
        "    {type: 'tool', tool: 'read', state: {status: 'completed', output: 'y'.repeat(5000)}},\n"
        "  ]})),\n"
        "];\n"
        "const lengths = m => m.slice(1).map(x => x.parts[0].text.length);\n"
        + script
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", program],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(result.stdout)


def test_opencode_summary_plugin_clips_oldest_reasoning_only_for_compaction():
    result = _run_plugin(
        """
const sizes = [60000, 60000, 60000, 300];
const hooks = await plugin.default.server({}, {budget: 70000});
const ordinary = history(sizes);
await hooks["experimental.chat.messages.transform"]({}, {messages: ordinary});
const head = history(sizes);
await hooks["experimental.session.compacting"]({sessionID: "ses_a"}, {context: []});
await hooks["experimental.chat.messages.transform"]({}, {messages: head});
const after = history(sizes);
await hooks["experimental.chat.messages.transform"]({}, {messages: after});
console.log(JSON.stringify({
  ordinary: lengths(ordinary), head: lengths(head), after: lengths(after),
  replies: head.slice(1).map(x => x.parts[1].text),
  tools: head.slice(1).map(x => x.parts[2].state.output.length),
  start: head[1].parts[0].text.slice(0, 3), id: plugin.default.id,
}));
"""
    )
    full = [60003, 60003, 60003, 303]
    # Ordinary turns and later transforms are never touched.
    assert result["ordinary"] == full and result["after"] == full
    # Oldest reasoning is clipped first, only until the remainder fits.
    assert result["head"][0] < 500 and result["head"][1] < 500
    assert result["head"][2:] == full[2:]
    assert sum(result["head"]) <= 70000
    assert result["start"] == "r0:"
    assert result["replies"] == ["reply 0", "reply 1", "reply 2", "reply 3"]
    assert result["tools"] == [5000] * 4
    # Guest-visible plugin identity is neutral.
    assert result["id"] == "summary-reasoning"


def test_opencode_summary_plugin_is_scoped_to_the_compacting_session():
    result = _run_plugin(
        """
const hooks = await plugin.default.server({}, {budget: 1000});
await hooks["experimental.session.compacting"]({sessionID: "ses_a"}, {context: []});
const b = history([90000], "ses_b");
await hooks["experimental.chat.messages.transform"]({}, {messages: b});
const a = history([90000], "ses_a");
await hooks["experimental.chat.messages.transform"]({}, {messages: a});
console.log(JSON.stringify([lengths(b)[0], lengths(a)[0]]));
"""
    )
    assert result[0] == 90003 and result[1] < 500


def test_opencode_summary_plugin_neutral_guest_text():
    text = _PLUGIN.read_text()
    for word in ("harbor", "lifeworld", "LifeWorld", "Trial", "R197", "v3.6", "benchmark", "platform"):
        assert word not in text


def test_opencode_config_declares_summary_plugin_budget(tmp_path):
    from harbor_cua.model_budget import opencode_token_budget

    agent = LifeWorldOpenCode(
        logs_dir=tmp_path,
        model_name="reasoning-model",
        config_directory="/home/user/.config/opencode",
    )
    agent.bind_model_service(service())
    config = agent._native_config()
    budget = opencode_token_budget(524288, 131072)
    assert config["plugin"] == [
        [
            "file:///home/user/.config/opencode/summary-reasoning.mjs",
            {"budget": budget["summary_reasoning_chars"]},
        ]
    ]
    # Even at one token per character the kept reasoning plus the compaction
    # threshold stays inside the upstream window with a full summary output.
    usable = budget["input_limit"] - budget["compaction_reserved"]
    assert usable + budget["summary_reasoning_chars"] + 4096 < 524288
    # Without a config directory nothing is declared.
    bare = LifeWorldOpenCode(logs_dir=tmp_path, model_name="reasoning-model")
    bare.bind_model_service(service())
    assert "plugin" not in bare._native_config()


def test_opencode_plugin_files_skip_the_offline_dependency_install(tmp_path):
    from harbor_cua.opencode import CuaOpenCode

    agent = LifeWorldOpenCode(
        logs_dir=tmp_path,
        model_name="reasoning-model",
        config_directory="/home/user/.config/opencode",
    )
    files = agent._compaction_plugin_files()
    root = "/home/user/.config/opencode"
    assert set(files) == {
        root + "/summary-reasoning.mjs",
        root + "/package.json",
        root + "/package-lock.json",
        root + "/node_modules/.package-lock.json",
    }
    assert files[root + "/summary-reasoning.mjs"] == _PLUGIN.read_bytes()
    # OpenCode 1.18.31 Npm.install returns without fetching when node_modules
    # exists and the lock root already lists every declared dependency.
    declared = json.loads(files[root + "/package.json"])["dependencies"]
    locked = json.loads(files[root + "/package-lock.json"])["packages"][""]["dependencies"]
    assert declared == locked == CuaOpenCode.PLUGIN_DEPENDENCY
    # The plugin needs nothing from that package.
    assert "import" not in _PLUGIN.read_text()
