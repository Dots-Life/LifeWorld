"""The installed client runs as a script beside its pinned SDK correction."""

import json
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


def test_installed_client_loads_sibling_terminal_correction(tmp_path):
    source = Path(__file__).parents[1] / "src/harbor_cua/openhands_sdk_client.py"
    client = tmp_path / "openhands_sdk_client.py"
    shutil.copyfile(source, client)
    (tmp_path / "openhands_terminal_patch.py").write_text(
        "def verify_or_apply(*, check=False):\n"
        "    raise RuntimeError('correction verified check=' + str(check))\n"
    )
    request = {"id": 1, "method": "initialize", "params": {}}
    result = subprocess.run(
        [sys.executable, str(client)],
        input=json.dumps(request) + "\n",
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert json.loads(result.stdout) == {
        "id": 1,
        "error": {"code": -32000, "message": "correction verified check=True"},
    }


def test_client_retries_only_the_pre_ready_mcp_connection(monkeypatch):
    source = Path(__file__).parents[1] / "src/harbor_cua/openhands_sdk_client.py"
    spec = importlib.util.spec_from_file_location("openhands_sdk_client_test", source)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    class MCPError(Exception):
        pass

    class Conversation:
        _agent_ready = False

        def __init__(self):
            self.calls = 0

        def send_message(self, text, sender):
            self.calls += 1
            assert (text, sender) == ("hello", "user")
            if self.calls < 3:
                raise MCPError("MCP Connection Failure")
            self._agent_ready = True

    sleeps = []
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    conversation = Conversation()

    module.send_message_with_mcp_retry(conversation, "hello", "user")

    assert conversation.calls == 3
    assert sleeps == [2.0, 4.0]


def test_client_does_not_retry_mcp_failure_after_ready():
    source = Path(__file__).parents[1] / "src/harbor_cua/openhands_sdk_client.py"
    spec = importlib.util.spec_from_file_location("openhands_sdk_ready_test", source)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    class MCPError(Exception):
        pass

    class Conversation:
        _agent_ready = True

        def __init__(self):
            self.calls = 0

        def send_message(self, text, sender):
            self.calls += 1
            raise MCPError("MCP Connection Failure")

    conversation = Conversation()
    with pytest.raises(MCPError, match="MCP Connection Failure"):
        module.send_message_with_mcp_retry(conversation, "hello", "user")
    assert conversation.calls == 1


def _load_client_module(module_name):
    source = Path(__file__).parents[1] / "src/harbor_cua/openhands_sdk_client.py"
    spec = importlib.util.spec_from_file_location(module_name, source)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_mcp_server_aliases_are_provider_safe():
    module = _load_client_module("openhands_sdk_alias_test")

    assert module.normalize_mcp_server_name("visa.zntravel.cn") == "visa_zntravel_cn"
    assert module.normalize_mcp_server_name("finance-zncloud") == "finance-zncloud"


def test_mcp_server_alias_is_bounded_and_deterministic():
    module = _load_client_module("openhands_sdk_long_alias_test")
    name = "product." * 20

    first = module.normalize_mcp_server_name(name)
    second = module.normalize_mcp_server_name(name)

    assert len(first) <= 64
    assert first == second
    assert first != module.normalize_mcp_server_name(name + "x")


def test_mcp_server_alias_collision_fails_closed():
    module = _load_client_module("openhands_sdk_alias_collision_test")

    with pytest.raises(ValueError, match="aliases collide"):
        module.build_mcp_config(
            [
                {
                    "name": "visa.example.cn",
                    "transport": "sse",
                    "url": "http://visa",
                },
                {
                    "name": "visa_example.cn",
                    "transport": "sse",
                    "url": "http://other",
                },
            ]
        )


def test_openhands_desktop_keys_return_real_observations_only_for_desktop():
    module = _load_client_module("openhands_sdk_desktop_observation_test")
    config = module.build_mcp_config(
        [
            {"name": name, "transport": "stdio", "command": "fixture", "args": []}
            for name in ["cua", "cua-desktop", "business"]
        ]
    )
    assert config["cua"]["env"] == {"DESKTOP_KEY_SCREENSHOT": "1"}
    assert config["cua-desktop"]["env"] == {"DESKTOP_KEY_SCREENSHOT": "1"}
    assert "env" not in config["business"]
