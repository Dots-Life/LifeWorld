"""Exercise the pinned SDK's real finish action and native question roundtrip."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading

import pytest

from harbor.agents.installed.base import AgentAPIError
from harbor_cua.native_conversation import run_native_conversation
from harbor_cua.openhands import OpenHandsConversationSession
from harbor_cua.stdio_transport import RemoteStdioTransport
from harbor_cua.native_final import NativeFinalTextProtocol
from test_native_stdio_transport import LocalEnvironment


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt_tokens_details", "http_status", "invalid_question"),
    [
        (None, 200, None),
        ({"cached_tokens": 6}, 200, None),
        ({"cached_tokens": 6, "cache_creation_tokens": 3}, 200, None),
        (None, 401, None),
        (None, 200, "string-options"),
        (None, 200, "duplicate-question"),
    ],
    ids=[
        "no-cache-details",
        "read-cache-only",
        "read-and-write-cache",
        "api-error",
        "string-options",
        "duplicate-question",
    ],
)
async def test_openhands_native_question_then_builtin_finish(
    tmp_path, prompt_tokens_details, http_status, invalid_question
):
    python = os.environ.get("HARBOR_CUA_TEST_OPENHANDS_PYTHON")
    if not python:
        pytest.skip("requires HARBOR_CUA_TEST_OPENHANDS_PYTHON with the pinned SDK")
    calls = []
    questions = [
        {
            "header": "预约时段",
            "question": "您希望预约哪个时段？",
            "options": [
                {"label": "9月24日 10:00", "description": "最早可预约的上午"},
                {"label": "9月24日 14:00"},
                {"label": "9月25日 10:00"},
                {"label": "9月25日 14:00"},
                {"label": "9月28日或之后再定"},
            ],
            "multiSelect": False,
        },
        {
            "header": "电子确认",
            "question": "您现在方便完成电子确认吗？",
            "options": [
                {"label": "已完成电子确认，可以预约"},
                {"label": "稍后完成，先保留时段建议"},
                {"label": "我需要协助，请说明具体步骤"},
            ],
            "multiSelect": False,
        },
    ]
    steps = [
        ("AskUserQuestion", {"questions": questions}),
        ("finish", {"message": "The request is complete."}),
    ]
    if invalid_question == "string-options":
        # The trial's unconstrained schema admitted string choices, which then
        # failed in the controller. SDK validation must allow the agent to retry.
        invalid = [
            {**row, "options": [choice["label"] for choice in row["options"]]}
            for row in questions
        ]
        steps.insert(0, ("AskUserQuestion", {"questions": invalid}))
    elif invalid_question == "duplicate-question":
        steps.insert(0, ("AskUserQuestion", {"questions": [questions[0]] * 2}))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            index = len(calls)
            calls.append(request)
            if index >= len(steps):
                self.send_error(400, "unexpected explicit fixture request")
                return
            name, args = steps[index]
            response = {
                "id": f"fixture-{index}",
                "object": "chat.completion",
                "created": 1,
                "model": request["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "I need your date first."
                            if name == "AskUserQuestion"
                            else None,
                            "tool_calls": [
                                {
                                    "id": f"tool-{index}",
                                    "type": "function",
                                    "function": {
                                        "name": name,
                                        "arguments": json.dumps(args),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            }
            if prompt_tokens_details is not None:
                response["usage"]["prompt_tokens_details"] = prompt_tokens_details
            if http_status == 401:
                response = {
                    "error": {
                        "type": "authentication_error",
                        "message": "Invalid API key in explicit test fixture",
                    }
                }
            body = json.dumps(response).encode()
            self.send_response(http_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Environment(LocalEnvironment):
        def __init__(self):
            self.questions, self.terminations = [], []

        _kwargs = {"user_mode": "simulator"}

        async def answer_user_question(self, question):
            raise AssertionError("simulator questions use the windowed port")

        async def ask_user_question(self, question):
            # v3.6 I-21: no answer within the window.
            self.questions.append(question)
            return None

        async def record_agent_termination(self, action):
            self.terminations.append(action)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    environment = Environment()
    native_env = {
        "DESKTOP_MODEL_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
        "DESKTOP_MODEL_API_KEY": "explicit-local-fixture",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "LITELLM_TELEMETRY": "False",
        "OPENHANDS_SUPPRESS_BANNER": "1",
    }
    if site := os.environ.get("HARBOR_CUA_TEST_OPENHANDS_SITE"):
        native_env["PYTHONPATH"] = site
    client = Path(__file__).parents[1] / "src/harbor_cua/openhands_sdk_client.py"
    transport = RemoteStdioTransport(
        environment,
        argv=[python, str(client)],
        env=native_env,
        cwd=str(tmp_path),
        root=str(tmp_path / "native-transport"),
    )
    await transport.prepare()
    parameters = {
        "model": "gpt-4o",
        "cwd": str(tmp_path),
        "config_directory": str(tmp_path / "config"),
        "mcp_servers": [],
        "options": {
            "reasoning_effort": None,
            "temperature": None,
            "collect_token_ids": False,
            "load_skills": False,
            "skill_paths": [],
            "max_iterations": 8,
        },
    }
    try:
        session = OpenHandsConversationSession(
            transport, parameters=parameters, environment=environment
        )
        execution = asyncio.wait_for(
            run_native_conversation(
                session,
                environment,
                NativeFinalTextProtocol.instructions + "\nComplete the request.",
                logs_dir=tmp_path / "logs",
                turn_protocol=NativeFinalTextProtocol,
            ),
            60,
        )
        if http_status == 401:
            with pytest.raises(AgentAPIError, match="LLMAuthenticationError"):
                await execution
            assert len(calls) == 1
            assert environment.questions == []
            assert environment.terminations == []
            return
        result = await execution
        assert result.message == "The request is complete."
        assert environment.questions == [
            "您希望预约哪个时段？\n"
            "- 9月24日 10:00: 最早可预约的上午\n"
            "- 9月24日 14:00: \n"
            "- 9月25日 10:00: \n"
            "- 9月25日 14:00: \n"
            "- 9月28日或之后再定: ",
            "您现在方便完成电子确认吗？\n"
            "- 已完成电子确认，可以预约: \n"
            "- 稍后完成，先保留时段建议: \n"
            "- 我需要协助，请说明具体步骤: ",
        ]
        assert environment.terminations == ["DONE"]
        assert len(calls) == len(steps)
        tools = {row["function"]["name"]: row["function"] for row in calls[0]["tools"]}
        question_schema = tools["AskUserQuestion"]["parameters"]["properties"][
            "questions"
        ]
        assert question_schema["type"] == "array"
        assert "question" in question_schema["items"]["required"]
        fields = question_schema["items"]["properties"]
        assert fields["question"]["type"] == "string"
        choice = fields["options"]["items"]
        assert choice["type"] == "object"
        assert "label" in choice["required"]
        assert choice["properties"]["label"]["type"] == "string"
        assert choice["properties"]["description"]["type"] == "string"
        assert "message" in tools["finish"]["parameters"]["properties"]
        assert "work_state" not in tools["finish"]["parameters"]["properties"]
        assert "final plain-text reply" in json.dumps(calls[0]["messages"][0])
        if invalid_question is not None:
            assert "Error validating tool 'AskUserQuestion'" in json.dumps(
                calls[1]["messages"]
            )
        content = calls[-1]["messages"][-1]["content"]
        assert len(content) == 1 and content[0]["type"] == "text"
        answers = json.loads(content[0]["text"])["answers"]
        assert set(answers) == {
            "您希望预约哪个时段？",
            "您现在方便完成电子确认吗？",
        }
        assert all(
            value == "The user did not answer the questions."
            for value in answers.values()
        )
    finally:
        await transport.close()
        server.shutdown()
        server.server_close()
        worker.join()
