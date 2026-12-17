import json
import os
import shlex
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.agents.lifeworld.claude import LifeWorldClaude
from harbor_cua.pdf_read_guard import decision


def read(path):
    return {"tool_name": "Read", "tool_input": {"file_path": str(path)}}


def test_pdf_guard_detects_extension_and_magic_without_reading_a_pipe(tmp_path):
    renamed = tmp_path / "合同.data"
    renamed.write_bytes(b"%PDF-1.4\n")
    for path in [renamed, tmp_path / "space name.PDF"]:
        output = decision(read(path))["hookSpecificOutput"]
        assert output["permissionDecision"] == "deny"
        assert "pdftotext" in output["permissionDecisionReason"]
    regular = tmp_path / "notes.txt"
    regular.write_text("A normal document")
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    assert decision(read(regular)) == {}
    assert decision(read(pipe)) == {}
    assert (
        decision({"tool_name": "Bash", "tool_input": {"file_path": str(renamed)}}) == {}
    )


async def test_native_pdf_capability_keeps_read_and_local_mode_preserves_other_hooks():
    agent = object.__new__(LifeWorldClaude)
    settings = json.dumps({"hooks": {"PostToolUse": [{"matcher": "Bash"}]}})
    agent._pdf_input = "native"
    assert await agent._native_settings(None, settings) == settings
    agent._pdf_input = "local"
    result = json.loads(await agent._native_settings(None, settings))
    assert result["hooks"]["PostToolUse"] == [{"matcher": "Bash"}]
    assert result["hooks"]["PreToolUse"][0]["matcher"] == "Read"
    del agent._pdf_input
    with pytest.raises(ValueError, match="not bound"):
        await agent._native_settings(None, None)


async def test_local_pdf_hook_reads_settings_path_only_inside_guest():
    agent = object.__new__(LifeWorldClaude)
    agent._pdf_input = "local"
    agent._working_directory = "/home/user/project"
    agent.exec_as_agent = AsyncMock(
        return_value=SimpleNamespace(
            return_code=0,
            stdout=json.dumps({"permissions": {"allow": ["Bash"]}}),
        )
    )
    environment = object()
    settings = await agent._native_settings(environment, "/home/user/my settings.json")
    result = json.loads(settings)
    assert result["permissions"] == {"allow": ["Bash"]}
    assert result["hooks"]["PreToolUse"][0]["matcher"] == "Read"
    call = agent.exec_as_agent.call_args
    assert call.args[0] is environment
    assert "'/home/user/my settings.json'" in call.args[1]
    assert call.kwargs["cwd"] == "/home/user/project"


async def test_production_hook_executes_without_a_private_source_file(tmp_path):
    agent = object.__new__(LifeWorldClaude)
    agent._pdf_input = "local"
    settings = json.loads(await agent._native_settings(None, None))
    command = settings["hooks"]["PreToolUse"][-1]["hooks"][0]["command"]
    assert "/desktop-helpers/clients/" not in command
    argv = shlex.split(command)
    document = tmp_path / "普通文档 ' with spaces.md"
    document.write_text("ordinary document, readable by the native Read tool")
    result = subprocess.run(
        argv,
        input=json.dumps(read(document)),
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout == ""
    assert result.stderr == ""
    pdf = tmp_path / "renamed-pdf.data"
    pdf.write_bytes(b"%PDF-1.4\n")
    result = subprocess.run(
        argv, input=json.dumps(read(pdf)), text=True, capture_output=True, check=True
    )
    assert (
        json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    )
    assert "pdftotext" in result.stdout
    assert result.stderr == ""
    invalid = subprocess.run(argv, input="{", text=True, capture_output=True)
    assert invalid.returncode == 2
