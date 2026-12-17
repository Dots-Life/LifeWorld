"""Pinned Claude Read uses a native PDF or recovers from the native Read hook."""

import base64
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
from unittest.mock import AsyncMock, patch

import pytest

from native_model_fixture import FixtureModel
from test_native_stdio_transport import LocalEnvironment
from harbor.agents.lifeworld.claude import LifeWorldClaude
from harbor.models.agent.context import AgentContext
from harbor_cua.claude_code import CuaClaudeCode
from harbor_cua.claude_sdk import CuaClaudeSDK
from harbor_cua.native_final import NativeFinalTextProtocol


def write_pdf(path):
    content = b"BT /F1 12 Tf 40 750 Td (PDF fixture total 125 EUR) Tj ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length "
        + str(len(content)).encode()
        + b" >>\nstream\n"
        + content
        + b"endstream",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, value in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + value + b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    path.write_bytes(data)


def documents(value):
    if isinstance(value, dict):
        if value.get("type") == "document":
            yield value
        for child in value.values():
            yield from documents(child)
    elif isinstance(value, list):
        for child in value:
            yield from documents(child)


@pytest.mark.asyncio
@pytest.mark.parametrize("pdf_input", ["local", "native"])
async def test_native_pdf_read_guard_and_document_roundtrip(tmp_path, pdf_input):
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    if not cli:
        pytest.skip("requires HARBOR_CUA_TEST_CLAUDE pointing to the pinned CLI")
    if not shutil.which("pdftotext"):
        pytest.skip("requires the desktop's poppler tools")
    # Explicit local-fixture resource location; the trusted stdio bridge does
    # not inherit pytest's PATH. No shared host installation is required.
    poppler_bin = os.environ.get("HARBOR_CUA_TEST_POPPLER_BIN")
    pdf_tool = (
        shlex.quote(str(Path(poppler_bin) / "pdftotext"))
        if poppler_bin
        else "pdftotext"
    )
    pdf = tmp_path / "statement.pdf"
    write_pdf(pdf)
    notes = tmp_path / "notes.md"
    notes.write_text("Read hook ordinary-file marker 89037")
    responses = [
        (
            "tool_use",
            {
                "type": "tool_use",
                "id": "read-notes",
                "name": "Read",
                "input": {"file_path": str(notes)},
            },
        ),
        (
            "tool_use",
            {
                "type": "tool_use",
                "id": "read-pdf",
                "name": "Read",
                "input": {"file_path": str(pdf)},
            },
        ),
    ]
    if pdf_input == "local":
        responses.append(
            (
                "tool_use",
                {
                    "type": "tool_use",
                    "id": "extract-pdf",
                    "name": "Bash",
                    "input": {
                        "command": pdf_tool
                        + " -layout "
                        + shlex.quote(str(pdf))
                        + " -",
                        "description": "Extract the PDF locally after the Read hook",
                    },
                },
            )
        )
    responses.append(
        ("end_turn", {"type": "text", "text": "The statement total is 125 EUR."})
    )
    model = FixtureModel(responses)

    class Environment(LocalEnvironment):
        async def record_agent_termination(self, action):
            assert action == "DONE"

    environment = Environment()
    agent = CuaClaudeSDK(
        harness_profile_import_path="harbor.agents.lifeworld.cua_profile:PROFILE",
        logs_dir=tmp_path / "logs",
        model_name="fixture-model",
        working_directory=str(tmp_path),
        config_directory=str(tmp_path / "config"),
        extra_env={
            "ANTHROPIC_BASE_URL": model.url,
            "ANTHROPIC_API_KEY": "explicit-local-fixture",
            "ANTHROPIC_AUTH_TOKEN": "explicit-local-fixture",
        },
    )
    agent.NATIVE_TURN_PROTOCOL = NativeFinalTextProtocol
    agent._pdf_input = pdf_input
    agent.native_transport_root = str(tmp_path / "transport")
    agent._claude_path_shell_prefix = lambda: (
        f"export PATH={shlex.quote(str(Path(cli).parent))}:$PATH; "
    )

    async def settings(environment, value):
        configured = await LifeWorldClaude._native_settings(agent, environment, value)
        if pdf_input == "native":
            return configured
        # Execute the actual inline production hook; only the host interpreter
        # differs from the image's fixed /usr/bin/python3.
        body = json.loads(configured)
        hook = body["hooks"]["PreToolUse"][-1]["hooks"][0]
        argv = shlex.split(hook["command"])
        argv[0] = sys.executable
        hook["command"] = shlex.join(argv)
        return json.dumps(body)

    agent._native_settings = settings
    try:
        with patch.object(CuaClaudeCode, "setup", new=AsyncMock()):
            await agent.setup(environment)
        await agent.run(
            "Read the PDF statement and report its total.", environment, AgentContext()
        )
        assert not model.errors
        assert agent._native_result["result"] == "The statement total is 125 EUR."
        assert "Read hook ordinary-file marker 89037" in json.dumps(model.calls[1])
        attached = list(documents(model.calls))
        if pdf_input == "local":
            assert len(model.calls) == 4
            assert (
                "This connection does not support PDF attachments in Read"
                in json.dumps(model.calls[2])
            )
            assert "PDF fixture total 125 EUR" in json.dumps(model.calls[3])
            assert attached == []
        else:
            assert len(model.calls) == 3
            assert len(attached) == 1
            source = attached[0]["source"]
            assert source["media_type"] == "application/pdf"
            assert base64.b64decode(source["data"]) == pdf.read_bytes()
    finally:
        model.close()
