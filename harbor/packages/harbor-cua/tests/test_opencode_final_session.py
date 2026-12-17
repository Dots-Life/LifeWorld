"""Real pinned OpenCode SSE, native question, and main-session final reply."""

import asyncio
import json
import os
from pathlib import Path
import sys

import pytest

from native_model_fixture import FixtureModel

from harbor.agents.lifeworld.configuration import opencode_config
from harbor_cua.native_conversation import run_native_conversation
from harbor_cua.opencode import OpenCodeServerSession
from harbor_cua.stdio_transport import RemoteStdioTransport
from harbor_cua.native_final import NativeFinalTextProtocol
from test_native_stdio_transport import LocalEnvironment


@pytest.mark.asyncio
async def test_opencode_native_question_then_final_text(tmp_path):
    cli = os.environ.get("HARBOR_CUA_TEST_OPENCODE")
    if not cli:
        pytest.skip("requires HARBOR_CUA_TEST_OPENCODE pointing to the pinned server")
    calls = []

    def responses(_index, request):
        if not request.get("tools"):
            return "end_turn", {"type": "text", "text": "Fixture task"}
        index = len(calls)
        calls.append(request)
        assert index < 2, "unexpected fixture request"
        if index:
            return "end_turn", {"type": "text", "text": "The work is complete."}
        name = "question"
        args = {
            "questions": [
                {
                    "question": "Which date?",
                    "header": "Date",
                    "options": [
                        {"label": "Friday", "description": "Use Friday"},
                        {"label": "Monday", "description": "Use Monday"},
                    ],
                }
            ]
        }
        return "tool_use", [
            {
                "type": "text",
                "text": "I will check your preference before completing the request.",
            },
            {"type": "tool_use", "id": f"call_{index}", "name": name, "input": args},
        ]

    class Environment(LocalEnvironment):
        def __init__(self):
            self.questions, self.terminations = [], []

        async def answer_user_question(self, question):
            self.questions.append(question)
            return "Friday"

        async def record_agent_termination(self, action):
            self.terminations.append(action)

    model = FixtureModel(responses)
    environment = Environment()
    config = tmp_path / "opencode.json"
    config.write_text(json.dumps(opencode_config("fixture", model.url + "/v1", [])))
    client = Path(__file__).parents[1] / "src/harbor_cua/opencode_http_client.py"
    native_env = {
        "OPENCODE_CONFIG": str(config),
        "DESKTOP_MODEL_API_KEY": "local-fixture",
        "OPENCODE_SERVER_PASSWORD": "explicit-local-fixture",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
    }
    transport = RemoteStdioTransport(
        environment,
        argv=[sys.executable, str(client)],
        env=native_env,
        cwd=str(tmp_path),
        root=str(tmp_path / "transport"),
    )
    await transport.prepare()
    try:
        session = OpenCodeServerSession(
            transport,
            environment=environment,
            argv=[cli, "serve", "--hostname", "127.0.0.1", "--port", "18432"],
            cwd=str(tmp_path),
            model="fixture",
            user=environment.default_user,
        )
        result = await asyncio.wait_for(
            run_native_conversation(
                session,
                environment,
                NativeFinalTextProtocol.instructions + "\nComplete the request.",
                logs_dir=tmp_path / "logs",
                turn_protocol=NativeFinalTextProtocol,
            ),
            60,
        )
        assert result.message == "The work is complete."
        assert len(environment.questions) == 1
        assert environment.terminations == ["DONE"]
        assert len(calls) == 2
        assert all(tool["name"] != "StructuredOutput" for tool in calls[0]["tools"])
        assert "final plain-text reply" in json.dumps(calls[0]["system"])
        assert "Friday" in json.dumps(calls[1]["messages"])
    finally:
        await transport.close()
        model.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [None, "replay", "summary", "auto_disabled", "repeated"]
)
async def test_native_overflow_compacts_media_and_resumes_once(tmp_path, failure):
    """Exercise the actual pinned process, including its synthetic input lineage."""
    from PIL import Image
    from harbor.agents.installed.base import AgentAPIError
    import random

    cli = os.environ.get("HARBOR_CUA_TEST_OPENCODE")
    if not cli:
        pytest.skip("requires the pinned OpenCode server")
    picture = tmp_path / "receipt.png"
    Image.frombytes("RGB", (512, 512), random.Random(17).randbytes(512 * 512 * 3)).save(
        picture
    )
    main_calls, summaries, rejected = [], [], []

    def responses(index, request):
        encoded = json.dumps(request)
        if (
            request.get("tools")
            and "Earlier user request" in encoded
            and "receipt.png" not in encoded
        ):
            return "end_turn", {"type": "text", "text": "Understood."}
        # Compaction has no tools and a dedicated history-summary instruction.
        if not request.get("tools"):
            if "receipt.png" not in encoded and "Earlier user request" not in encoded:
                return "end_turn", {"type": "text", "text": "Receipt task"}
            summaries.append(index)
            if failure != "summary":
                return "end_turn", {
                    "type": "text",
                    "text": "The user requested the receipt check. The receipt image was read. Continue by asking which date, then finish.",
                }
        else:
            main_calls.append(index)
            if len(main_calls) == 1:
                return "tool_use", {
                    "type": "tool_use",
                    "id": "call_read",
                    "name": "read",
                    "input": {"filePath": str(picture)},
                }
            if len(encoded) < 200000 and failure != "repeated":
                if "Friday" in encoded:
                    return "end_turn", {
                        "type": "text",
                        "text": "The receipt check is complete for Friday.",
                    }
                return "tool_use", {
                    "type": "tool_use",
                    "id": "call_question",
                    "name": "question",
                    "input": {
                        "questions": [
                            {
                                "question": "Which date?",
                                "header": "Date",
                                "options": [
                                    {"label": "Friday", "description": "Use Friday"},
                                    {"label": "Monday", "description": "Use Monday"},
                                ],
                            }
                        ]
                    },
                }
        rejected.append(index)
        return "http_error", {
            "status": 413,
            "body": {
                "type": "error",
                "error": {
                    "type": "request_too_large",
                    "message": "Request exceeds the maximum size.",
                },
            },
        }

    class Environment(LocalEnvironment):
        def __init__(self):
            self.questions, self.terminations = [], []

        async def answer_user_question(self, question):
            self.questions.append(question)
            return "Friday"

        async def record_agent_termination(self, action):
            self.terminations.append(action)

    model, environment = FixtureModel(responses), Environment()
    config = tmp_path / "opencode.json"
    settings = opencode_config("fixture", model.url + "/v1", [])
    settings["compaction"] = {"auto": failure != "auto_disabled"}
    config.write_text(json.dumps(settings))
    client = Path(__file__).parents[1] / "src/harbor_cua/opencode_http_client.py"
    transport = RemoteStdioTransport(
        environment,
        argv=[sys.executable, str(client)],
        env={
            "OPENCODE_CONFIG": str(config),
            "DESKTOP_MODEL_API_KEY": "local-fixture",
            "OPENCODE_SERVER_PASSWORD": "explicit-local-fixture",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
        },
        cwd=str(tmp_path),
        root=str(tmp_path / "transport"),
    )
    await transport.prepare()
    session = OpenCodeServerSession(
        transport,
        environment=environment,
        argv=[cli, "serve", "--hostname", "127.0.0.1", "--port", "18432"],
        cwd=str(tmp_path),
        model="fixture",
        user=environment.default_user,
    )
    try:
        runner = run_native_conversation
        if failure == "replay":
            from harbor_cua.native_conversation import run_final_text_conversation

            await session.start()
            session.input_logs_dir = tmp_path / "logs"
            await session.execute_turn(
                "Earlier user request: keep the receipt date unchanged."
            )
            session.system_instructions = NativeFinalTextProtocol.instructions
            session.final_text_ends_episode = True

            async def runner(
                session, environment, instruction, *, logs_dir, turn_protocol
            ):
                try:
                    return await run_final_text_conversation(
                        session, environment, instruction, logs_dir=logs_dir
                    )
                finally:
                    await session.close(force=True)

        running = runner(
            session,
            environment,
            "Check receipt.png, ask the date, then complete the work.",
            logs_dir=tmp_path / "logs",
            turn_protocol=NativeFinalTextProtocol,
        )
        if failure not in (None, "replay"):
            with pytest.raises(AgentAPIError):
                await asyncio.wait_for(running, 60)
            assert environment.terminations == []
            if failure == "repeated":
                assert session.recovery.attempts == 4
            finished_count = len(model.calls)
            await asyncio.sleep(0.2)
            assert len(model.calls) == finished_count
        else:
            result = await asyncio.wait_for(running, 60)
            assert result.message == "The receipt check is complete for Friday."
            assert environment.terminations == ["DONE"]
            assert len(environment.questions) == 1
            assert len(rejected) == len(summaries) == 1
            assert (
                model.request_bytes[summaries[0]] < model.request_bytes[rejected[0]] / 2
            )
            assert (
                model.request_bytes[main_calls[-1]]
                < model.request_bytes[rejected[0]] / 2
            )
            assert len(session.accepted_inputs) == (2 if failure == "replay" else 1)
            assert session.input_lineage and all(
                source in session.accepted_inputs
                for source in session.input_lineage.values()
            )
            journal = [
                json.loads(line)
                for line in (tmp_path / "logs/native-host-inputs.jsonl")
                .read_text()
                .splitlines()
            ]
            assert sum(row["source"] == "initial_task" for row in journal) == (
                2 if failure == "replay" else 1
            )
            assert any(row["source"] == "native_compaction" for row in journal)
        assert not model.errors
    finally:
        (tmp_path / "recovery-receipt.json").write_text(
            json.dumps(
                {
                    "scenario": failure or "single-turn",
                    "request_bytes": model.request_bytes,
                    "main_request_indices": main_calls,
                    "summary_request_indices": summaries,
                    "rejected_request_indices": rejected,
                    "accepted_inputs": sorted(session.accepted_inputs),
                    "input_lineage": session.input_lineage,
                    "terminations": environment.terminations,
                    "native_recovery_attempts": session.recovery.attempts,
                },
                indent=2,
            )
            + "\n"
        )
        await transport.close()
        model.close()
