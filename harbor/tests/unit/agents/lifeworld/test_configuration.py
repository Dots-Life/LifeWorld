import json
import tomllib

import pytest

from harbor.agents.factory import AgentFactory
from harbor.agents.lifeworld.configuration import (
    VERSIONS,
    PROTOCOLS,
    opencode_config,
)




def test_native_config_separates_command_args_and_model_credentials(tmp_path):
    mcp = [
        {
            "name": "desktop",
            "transport": "stdio",
            "command": "/usr/local/bin/xdg-desktop-bridge",
            "args": ["--stdio"],
        }
    ]
    from harbor.agents.lifeworld.adapters import LifeWorldCodex
    from harbor.models.task.config import MCPServerConfig

    client = LifeWorldCodex(
        logs_dir=tmp_path,
        model_name="model",
        mcp_servers=[MCPServerConfig(**item) for item in mcp],
    )
    codex = tomllib.loads(client._build_config_toml("http://computer.test"))
    assert codex["web_search"] == "disabled"
    assert codex["mcp_servers"]["desktop"]["command"] == mcp[0]["command"]
    assert codex["mcp_servers"]["desktop"]["args"] == ["--stdio"]
    assert codex["model_providers"]["local"]["wire_api"] == "responses"
    code = opencode_config(
        "model",
        "http://gateway.test",
        mcp,
        token_limits={"context_window": 524288, "max_output_tokens": 131072},
    )
    assert (
        code["provider"]["local"]["options"]["apiKey"]
        == "{env:DESKTOP_MODEL_API_KEY}"
    )
    assert code["mcp"]["desktop"]["timeout"] == 360000
    assert code["mcp"]["desktop"]["command"] == [mcp[0]["command"], "--stdio"]


@pytest.mark.parametrize("mode", [None, "live", "cached", "indexed"])
def test_world_codex_cannot_enable_an_unavailable_search_route(tmp_path, mode):
    from harbor.agents.lifeworld.adapters import LifeWorldCodex

    with pytest.raises(ValueError, match="does not provide web search"):
        LifeWorldCodex(logs_dir=tmp_path, model_name="fixture", web_search=mode)


def test_world_claude_disables_search_even_with_policy_override(tmp_path):
    from harbor.agents.lifeworld.claude import LifeWorldClaude
    from harbor.agents.lifeworld.turn_protocol import PROTOCOL, TURN_INSTRUCTIONS

    agent = LifeWorldClaude(
        logs_dir=tmp_path, model_name="fixture", disallowed_tools_override=()
    )
    policy = agent._effective_tool_policy()
    assert {"WebSearch", "WebFetch"} <= set(policy.disallowed_tools)
    assert policy.append_system_prompt == TURN_INSTRUCTIONS == PROTOCOL.instructions
    # v3.6 F-9: personal-computer identity, no platform/harness narration.
    assert "personal assistant running on this person's own computer" in TURN_INSTRUCTIONS
    assert "do not reach you by themselves" in TURN_INSTRUCTIONS
    for meta in ("platform", "harness", "[DONE]"):
        assert meta not in TURN_INSTRUCTIONS.lower() if meta != "[DONE]" else meta not in TURN_INSTRUCTIONS


@pytest.mark.asyncio
@pytest.mark.parametrize("user", ["root", "0", None, "resident"])
async def test_native_world_setup_requires_the_guest_persona(tmp_path, user):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from harbor.agents.lifeworld.adapters import LifeWorldCodex

    agent = LifeWorldCodex(logs_dir=tmp_path, model_name="fixture")
    environment = SimpleNamespace(
        default_user=user, evaluator_runtime_user=lambda: "user", exec=AsyncMock()
    )
    with pytest.raises(ValueError, match="evaluated guest user"):
        await agent.setup(environment)
    environment.exec.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_setup_uses_persona_with_controller_outside_guest(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from harbor.agents.lifeworld.adapters import LifeWorldCodex
    from harbor_cua.codex_server import CuaCodexAppServer

    setup = AsyncMock()
    monkeypatch.setattr(CuaCodexAppServer, "setup", setup)
    agent = LifeWorldCodex(logs_dir=tmp_path, model_name="fixture")
    environment = SimpleNamespace(
        default_user="user",
        evaluator_runtime_user=lambda: "user",
        open_native_process=AsyncMock(),
        complete_native_bootstrap=AsyncMock(),
        guest_model_base_url=lambda value: value,
    )
    await agent.setup(environment)
    setup.assert_awaited_once_with(environment)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["codex", "opencode"])
async def test_native_setup_writes_guest_model_endpoint_into_client_config(
    tmp_path, monkeypatch, name
):
    import shlex
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from harbor.agents.lifeworld.adapters import LifeWorldCodex, LifeWorldOpenCode
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment

    upstream = "http://10.0.0.1:19968"
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", upstream)
    files = {}

    def stage(target, data):
        files[target] = data.decode()
        return ":"

    monkeypatch.setattr("harbor_cua.codex_server.native_write_command", stage)
    monkeypatch.setattr("harbor_cua.opencode.native_write_command", stage)

    async def execute(command, **kwargs):
        if command.endswith("command -v " + name):
            output = "/usr/local/bin/" + name
        elif command.endswith(" --version"):
            output = VERSIONS[name]
        else:
            output = ""
        words = shlex.split(command)
        if "printf" in words:
            files[words[-1]] = words[words.index("printf") + 2]
        return SimpleNamespace(return_code=0, stdout=output, stderr="")

    endpoint_resolver = object.__new__(LifeWorldCuaEnvironment)
    environment = SimpleNamespace(
        default_user="user",
        evaluator_runtime_user=lambda: "user",
        open_native_process=AsyncMock(),
        complete_native_bootstrap=AsyncMock(),
        guest_model_base_url=endpoint_resolver.guest_model_base_url,
        exec=AsyncMock(side_effect=execute),
        upload_file=AsyncMock(),
    )
    agent_type = LifeWorldCodex if name == "codex" else LifeWorldOpenCode
    agent = agent_type(
        logs_dir=tmp_path,
        model_name="deepseek-v4.1-flash",
        working_directory="/home/user/Documents",
        config_directory="/home/user/.config/assistant",
        extra_env={
            "DESKTOP_MODEL_BASE_URL": upstream,
            "DESKTOP_MODEL_API_KEY": "trial-scoped-fixture",
        },
    )
    agent._model_token_limits = {"context_window": 524288, "max_output_tokens": 131072}
    await agent.setup(environment)
    if name == "codex":
        data = tomllib.loads(files["/home/user/.config/assistant/config.toml"])
        endpoint = data["model_providers"]["local"]["base_url"]
    else:
        data = json.loads(files["/home/user/.config/assistant/config.json"])
        endpoint = data["provider"]["local"]["options"]["baseURL"]
        # v3.6 I-8: the summary-reasoning plugin and its dependency record
        # are written next to the configuration that declares the plugin.
        plugin = "/home/user/.config/assistant/summary-reasoning.mjs"
        assert data["plugin"][0][0] == "file://" + plugin
        assert "experimental.session.compacting" in files[plugin]
        assert json.loads(files["/home/user/.config/assistant/package-lock.json"])[
            "packages"
        ][""]["dependencies"] == {"@opencode-ai/plugin": "1.18.31"}
        assert "/home/user/.config/assistant/node_modules/.package-lock.json" in files
    assert endpoint == "http://assistant.home.arpa:8000/v1"
    assert upstream not in json.dumps(files)
    assert "trial-scoped-fixture" not in json.dumps(files)
    assert agent._native_transport.config["env"]["DESKTOP_MODEL_API_KEY"] == (
        "trial-scoped-fixture"
    )


@pytest.mark.asyncio
async def test_openhands_setup_does_not_open_a_guest_process(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from harbor.agents.lifeworld.adapters import LifeWorldOpenHands

    agent = LifeWorldOpenHands(logs_dir=tmp_path, model_name="fixture")
    agent.exec_as_agent = AsyncMock(
        return_value=SimpleNamespace(
            return_code=0, stdout=VERSIONS["openhands-sdk"], stderr=""
        )
    )

    await agent.install(SimpleNamespace())

    agent.exec_as_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_openhands_stages_all_runtime_assets_in_a_user_writable_root(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from harbor.agents.lifeworld.adapters import LifeWorldOpenHands

    agent = LifeWorldOpenHands(logs_dir=tmp_path, model_name="fixture")
    upload = AsyncMock()

    client = await agent._install_runtime_client(SimpleNamespace(upload_file=upload))

    assert client.startswith("/tmp/lifeworld-openhands-")
    assert upload.await_count == len(agent.RUNTIME_CLIENT_FILES)
    targets = {call.args[1] for call in upload.await_args_list}
    assert targets == {
        client.rsplit("/", 1)[0] + "/" + name for name in agent.RUNTIME_CLIENT_FILES
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "claude-code"])
async def test_guest_logs_cannot_replace_native_controller_evidence(tmp_path, harness):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from harbor.agents.lifeworld.adapters import LifeWorldCodex
    from harbor.agents.lifeworld.claude import LifeWorldClaude
    from harbor.trial.trial import Trial

    trial = object.__new__(Trial)
    trial.config = SimpleNamespace(interaction=SimpleNamespace(mode="agent"))
    agent_type = LifeWorldClaude if harness == "claude-code" else LifeWorldCodex
    trial._agent = agent_type(logs_dir=tmp_path, model_name="fixture")
    trial._are_agent_logs_downloaded = False
    trial._environment = SimpleNamespace(
        is_mounted=False,
        download_dir=AsyncMock(
            side_effect=AssertionError("would overwrite protected evidence")
        ),
    )
    evidence = tmp_path / "agent-observations.jsonl"
    evidence.write_text("controller-owned")
    await trial._maybe_download_logs("/logs/agent", tmp_path)
    trial._environment.download_dir.assert_not_awaited()
    assert evidence.read_text() == "controller-owned"


@pytest.mark.asyncio
async def test_native_episode_is_sealed_after_all_streamed_observations(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from harbor.agents.lifeworld.adapters import LifeWorldCodex
    from harbor.models.agent.context import AgentContext
    from harbor_cua.codex_server import CuaCodexAppServer
    from harbor_cua.native_conversation import NativeTurnResult

    agent = LifeWorldCodex(logs_dir=tmp_path, model_name="fixture")

    async def run(self, instruction, environment, context):
        self._native_transport = SimpleNamespace(
            exit_receipt=SimpleNamespace(world_time_ns=1_790_000_000_000_000_000)
        )
        self._native_result = NativeTurnResult(
            "native-session", "last-turn", "File saved"
        )

    monkeypatch.setattr(CuaCodexAppServer, "run", run)
    await agent.run("Save the file", SimpleNamespace(), AgentContext())
    rows = [
        {
            "method": "item/completed",
            "params": {
                "item": {"type": "agentMessage", "text": "Late mirrored content"}
            },
        }
    ]
    (tmp_path / "native-events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    (tmp_path / "native-events.timing.jsonl").write_text(
        json.dumps(
            {
                "line": 1,
                "world_time": "2026-09-18T12:00:00+00:00",
                "host_observed_at": "2026-09-18T12:00:00+00:00",
                "source_id": "fixture-source",
            }
        )
        + "\n"
    )
    agent.populate_context_post_run(AgentContext())
    assert not json.loads((tmp_path / "trajectory.json").read_text())["extra"][
        "run_complete"
    ]
    agent.finalize_observations()
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert [step["message"] for step in trajectory["steps"]] == [
        "Late mirrored content",
        "File saved",
    ]
    assert trajectory["extra"]["run_complete"]
