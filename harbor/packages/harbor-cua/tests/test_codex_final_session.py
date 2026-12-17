"""Pinned app-server question, intermediate prose, and final delivery with a background command."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading

import pytest

from harbor_cua.codex_server import CodexAppServerSession
from harbor_cua.native_conversation import run_native_conversation
from harbor_cua.stdio_transport import RemoteStdioTransport
from harbor_cua.native_final import NativeFinalTextProtocol
from test_native_stdio_transport import LocalEnvironment


@pytest.mark.asyncio
async def test_codex_native_question_and_final_do_not_wait_for_background(tmp_path):
    cli = os.environ.get("HARBOR_CUA_TEST_CODEX")
    if not cli:
        pytest.skip("requires HARBOR_CUA_TEST_CODEX pointing to the pinned app-server")
    calls, errors = [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            index = len(calls)
            calls.append(request)
            (tmp_path / "requests.json").write_text(json.dumps(calls, indent=2))
            try:
                assert index < 3
                if index < 2:
                    args = (
                        {
                            "questions": [
                                {
                                    "id": "date",
                                    "header": "Date",
                                    "question": "Which date?",
                                    "options": [
                                        {
                                            "label": "Friday",
                                            "description": "Use Friday",
                                        },
                                        {
                                            "label": "Monday",
                                            "description": "Use Monday",
                                        },
                                    ],
                                }
                            ]
                        }
                        if index == 0
                        else {
                            "cmd": "sleep 15; printf ready",
                            "yield_time_ms": 1000,
                            "max_output_tokens": 100,
                        }
                    )
                    output = [
                        {
                            "type": "message",
                            "id": f"prose_{index}",
                            "role": "assistant",
                            "status": "completed",
                            "phase": "commentary",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "I will continue after this tool.",
                                    "annotations": [],
                                }
                            ],
                        },
                        {
                            "type": "function_call",
                            "id": f"fc_{index}",
                            "call_id": f"call_{index}",
                            "name": "request_user_input"
                            if index == 0
                            else "exec_command",
                            "arguments": json.dumps(args),
                        },
                    ]
                else:
                    output = [
                        {
                            "type": "message",
                            "id": f"msg_{index}",
                            "role": "assistant",
                            "status": "completed",
                            "phase": "final_answer",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "The work is complete.",
                                    "annotations": [],
                                }
                            ],
                        }
                    ]
                response = {
                    "id": f"resp_{index}",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": request["model"],
                    "output": output,
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "total_tokens": 15,
                    },
                }
                events = [
                    {
                        "type": "response.created",
                        "response": {**response, "status": "in_progress", "output": []},
                    }
                ]
                for position, item in enumerate(output):
                    events += [
                        {
                            "type": "response.output_item.added",
                            "output_index": position,
                            "item": item,
                        },
                        {
                            "type": "response.output_item.done",
                            "output_index": position,
                            "item": item,
                        },
                    ]
                events.append({"type": "response.completed", "response": response})
            except Exception as error:
                errors.append(str(error))
                self.send_error(400, "explicit fixture rejected request")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for event in events:
                self.wfile.write(
                    (
                        "event: "
                        + event["type"]
                        + "\ndata: "
                        + json.dumps(event)
                        + "\n\n"
                    ).encode()
                )
            self.wfile.flush()

    class Environment(LocalEnvironment):
        def __init__(self):
            self.questions, self.terminations = [], []

        async def answer_user_question(self, question):
            self.questions.append(question)
            return "Friday"

        async def record_agent_termination(self, action):
            self.terminations.append(action)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    environment = Environment()
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.toml").write_text(f"""model = "gpt-5.1-codex"
model_provider = "fixture"
approval_policy = "never"
sandbox_mode = "danger-full-access"
[features]
default_mode_request_user_input = true
[model_providers.fixture]
name = "Explicit local fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
env_key = "FIXTURE_MODEL_KEY"
""")
    transport = RemoteStdioTransport(
        environment,
        argv=[cli, "app-server", "--listen", "stdio://"],
        env={"CODEX_HOME": str(config), "FIXTURE_MODEL_KEY": "local-fixture"},
        cwd=str(tmp_path),
        root=str(tmp_path / "transport"),
    )
    await transport.prepare()
    try:
        session = CodexAppServerSession(
            transport,
            environment=environment,
            model="gpt-5.1-codex",
            provider="fixture",
            cwd=str(tmp_path),
        )
        result = await asyncio.wait_for(
            run_native_conversation(
                session,
                environment,
                NativeFinalTextProtocol.instructions
                + "\nPrepare and deliver the result.",
                logs_dir=tmp_path / "logs",
                turn_protocol=NativeFinalTextProtocol,
            ),
            60,
        )
        assert not errors
        assert result.message == "The work is complete."
        assert len(environment.questions) == 1
        assert "Which date?" in environment.questions[0]
        assert environment.terminations == ["DONE"]
        assert len(calls) == 3
        assert "Friday" in json.dumps(calls[1]["input"])
        assert "session ID" in json.dumps(calls[2]["input"])
        assert calls[0].get("text", {}).get("format", {}).get("type") != "json_schema"
        assert "final plain-text reply" in json.dumps(calls[0]["input"])
    finally:
        await transport.close()
        server.shutdown()
        server.server_close()
        worker.join()
