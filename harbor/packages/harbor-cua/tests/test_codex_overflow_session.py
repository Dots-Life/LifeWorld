"""Pinned Codex recovers a real visual-byte overflow through its own compactor."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import random
import threading

import pytest
from PIL import Image

from harbor_cua.codex_server import CodexAppServerSession
from harbor_cua.native_conversation import run_native_conversation
from harbor_cua.native_final import NativeFinalTextProtocol
from harbor_cua.stdio_transport import RemoteStdioTransport
from test_native_stdio_transport import LocalEnvironment


@pytest.mark.asyncio
async def test_visual_overflow_compacts_and_resumes_without_duplicate_user_input(
    tmp_path,
):
    cli = os.environ.get("HARBOR_CUA_TEST_CODEX")
    if not cli:
        pytest.skip("requires pinned Codex app-server")
    shot = tmp_path / "shot.png"
    Image.frombytes("RGB", (800, 600), random.Random(1).randbytes(800 * 600 * 3)).save(
        shot
    )
    requests = []
    compacted = False

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            nonlocal compacted
            data = self.rfile.read(int(self.headers["Content-Length"]))
            value = json.loads(data)
            requests.append({"size": len(data), "input": value["input"]})
            if len(data) > 200_000:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                error = {
                    "type": "response.failed",
                    "sequence_number": 0,
                    "response": {
                        "id": "too-large",
                        "object": "response",
                        "status": "failed",
                        "output": [],
                        "usage": None,
                        "error": {
                            "code": "context_length_exceeded",
                            "message": "Input exceeds the provider request capacity: reduce the input context.",
                        },
                    },
                }
                self.wfile.write(
                    (
                        "event: response.failed\ndata: " + json.dumps(error) + "\n\n"
                    ).encode()
                )
                return
            summary = "CONTEXT CHECKPOINT COMPACTION" in json.dumps(value["input"])
            if len(requests) == 1:
                output = [
                    {
                        "type": "function_call",
                        "id": "fc1",
                        "call_id": "view1",
                        "name": "view_image",
                        "arguments": json.dumps({"path": str(shot)}),
                    }
                ]
            else:
                compacted |= summary
                output = [
                    {
                        "type": "message",
                        "id": "msg" + str(len(requests)),
                        "role": "assistant",
                        "status": "completed",
                        "phase": "final_answer",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Image inspected; finish retained task."
                                if summary
                                else "The work is complete.",
                                "annotations": [],
                            }
                        ],
                    }
                ]
            response = {
                "id": "resp" + str(len(requests)),
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": value["model"],
                "output": output,
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            }
            events = [
                {
                    "type": "response.created",
                    "response": {**response, "status": "in_progress", "output": []},
                }
            ]
            for i, item in enumerate(output):
                events += [
                    {
                        "type": "response.output_item.added",
                        "output_index": i,
                        "item": item,
                    },
                    {
                        "type": "response.output_item.done",
                        "output_index": i,
                        "item": item,
                    },
                ]
            events.append({"type": "response.completed", "response": response})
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
            self.terminations = []

        async def record_agent_termination(self, action):
            self.terminations.append(action)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    env = Environment()
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.toml").write_text(f"""model = "gpt-5.1-codex"
model_provider = "fixture"
approval_policy = "never"
sandbox_mode = "danger-full-access"
[model_providers.fixture]
name = "Explicit local fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
env_key = "FIXTURE_MODEL_KEY"
""")
    transport = RemoteStdioTransport(
        env,
        argv=[cli, "app-server", "--listen", "stdio://"],
        env={"CODEX_HOME": str(config), "FIXTURE_MODEL_KEY": "fixture"},
        cwd=str(tmp_path),
        root=str(tmp_path / "transport"),
    )
    await transport.prepare()
    try:
        session = CodexAppServerSession(
            transport,
            environment=env,
            model="gpt-5.1-codex",
            provider="fixture",
            cwd=str(tmp_path),
        )
        result = await asyncio.wait_for(
            run_native_conversation(
                session,
                env,
                NativeFinalTextProtocol.instructions
                + "\nInspect the image and finish.",
                logs_dir=tmp_path / "logs",
                turn_protocol=NativeFinalTextProtocol,
            ),
            90,
        )
        assert result.message == "The work is complete."
        assert compacted and session.size_recoveries == 1
        assert env.terminations == ["DONE"]
        assert any(row["size"] > 200_000 for row in requests)
        assert requests[-1]["size"] < 200_000
        assert (
            sum(
                "Inspect the image and finish." in str(part)
                for part in requests[-1]["input"]
            )
            == 1
        )
    finally:
        await transport.close()
        server.shutdown()
        server.server_close()
        worker.join()
