"""Native Actor CLI -> isolated LiteLLM -> controlled provider wire regression.

Opt in with LIFEWORLD_ACTOR_WIRE_TESTS=1, HARBOR_CUA_TEST_CLAUDE and
LIFEWORLD_MODEL_PROXY_PYTHON. Every listener, credential and state directory is
local to this fixture; no formal Trial or external model service is used.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import threading
import time
from uuid import uuid4

import httpx
import pytest

from lifeworld.model_service.configuration import model_digest, prepare_service
from lifeworld.model_service.dump import identity_for_token, register_identity
from lifeworld.model_service.participants import ParticipantSessions

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    os.environ.get("LIFEWORLD_ACTOR_WIRE_TESTS") != "1",
    reason="explicit native CLI / locked LiteLLM local wire test",
)


@pytest.fixture(scope="module")
def actor_wire_service(tmp_path_factory):
    cli = os.environ.get("HARBOR_CUA_TEST_CLAUDE")
    proxy_python = os.environ.get("LIFEWORLD_MODEL_PROXY_PYTHON")
    if not cli or not proxy_python:
        pytest.fail(
            "native Actor wire test requires explicit CLI and proxy interpreter"
        )
    assert Path(cli).is_file() and Path(proxy_python).is_file()
    root = tmp_path_factory.mktemp("actor-wire")
    requests, errors = defaultdict(list), []

    class Provider(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_POST(self):
            try:
                assert self.path == "/v1/chat/completions"
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                captured = requests[body["model"]]
                captured.append(body)
                tools = body.get("tools") or []
                assert len(tools) == 1  # no shell, desktop or inherited SDK tools
                tool = tools[0]["function"]["name"]
                assert tool.endswith("record_fixture")
                if len(captured) == 1:
                    delta = {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "controlled-call-1",
                                "type": "function",
                                "function": {
                                    "name": tool,
                                    "arguments": '{"value":"once"}',
                                },
                            }
                        ],
                    }
                    finish = "tool_calls"
                else:
                    assert len(captured) == 2
                    assert any(
                        message.get("role") == "tool"
                        and "fixture-committed-once" in json.dumps(message)
                        for message in body["messages"]
                    )
                    delta = {
                        "role": "assistant",
                        "content": "The authorized action completed once.",
                    }
                    finish = "stop"
                assert body.get("stream") is True
                chunk = {
                    "id": "chatcmpl-controlled",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": body["model"],
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 15,
                        "total_tokens": 115,
                    },
                }
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(
                    ("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode()
                )
                self.wfile.flush()
            except Exception as error:
                errors.append(f"{type(error).__name__}: {error}")
                self.send_error(400, "controlled provider rejected fixture request")

    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    provider_thread = threading.Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        proxy_port = sock.getsockname()[1]
    base = {
        "model_name": "wire-default",
        "litellm_params": {
            "model": "custom_openai/controlled-default",
            "api_base": f"http://127.0.0.1:{provider.server_port}/v1",
            "api_key": "os.environ/LIFEWORLD_ACTOR_WIRE_PROVIDER_KEY",
            "max_parallel_requests": 2,
            # Match the existing deepseek-flash MaaS route: it thinks by
            # default and does not accept OpenAI's reasoning_effort parameter.
            # Keep global drop_params=False so other unsupported fields fail.
            "additional_drop_params": ["reasoning_effort", "client_metadata"],
        },
        "model_info": {
            "supported_endpoints": ["/v1/messages", "/v1/chat/completions"],
            "max_input_tokens": 1048576,
            "max_output_tokens": 131072,
            "harness_capabilities": {
                "supports_vision": False,
                "send_reasoning_content": False,
                "force_string_serializer": False,
            },
        },
    }
    disabled = deepcopy(base)
    disabled["model_name"] = "wire-disabled"
    disabled["litellm_params"].update(
        model="custom_openai/controlled-disabled",
        extra_body={"thinking": {"type": "disabled"}},
    )
    disabled["model_info"]["max_output_tokens"] = 8192
    models = [base, disabled]
    prepare_service(
        root,
        models,
        default_model="wire-default",
        litellm_revision="explicit-local-fixture",
    )
    (root / "availability.json").write_text(
        json.dumps(
            {
                model["model_name"]: {
                    "digest": model_digest(model),
                    "protocols": ["anthropic"],
                }
                for model in models
            }
        )
    )
    python_paths = [str(ROOT)]
    if litellm_root := os.environ.get("LIFEWORLD_LITELLM_ROOT"):
        python_paths.append(litellm_root)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": os.pathsep.join(python_paths),
        "LIFEWORLD_MODEL_GATEWAY_STATE": str(root),
        "LIFEWORLD_ACTOR_WIRE_PROVIDER_KEY": "explicit-local-fixture-only",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    }
    process = None
    logfile = (root / "proxy.log").open("w")
    try:
        process = subprocess.Popen(
            [
                proxy_python,
                "-m",
                "lifeworld.model_service.supervisor",
                "--workers",
                "1",
                "--config",
                str(root / "litellm.yaml"),
                "--host",
                "127.0.0.1",
                "--port",
                str(proxy_port),
            ],
            env=env,
            stdout=logfile,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        url = f"http://127.0.0.1:{proxy_port}"
        with httpx.Client(timeout=1, trust_env=False) as client:
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    pytest.fail(f"local LiteLLM exited; inspect {root / 'proxy.log'}")
                try:
                    if client.get(url + "/health/liveliness").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.25)
            else:
                pytest.fail(
                    f"local LiteLLM startup timeout; inspect {root / 'proxy.log'}"
                )
        yield root, url, cli, requests, errors
    finally:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
        logfile.close()
        provider.shutdown()
        provider.server_close()
        provider_thread.join(timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "alias,provider_model,maximum,thinking",
    [
        ("wire-default", "controlled-default", 32000, None),
        ("wire-disabled", "controlled-disabled", 8192, {"type": "disabled"}),
    ],
)
async def test_actor_native_cli_model_settings_reach_registered_provider(
    actor_wire_service,
    monkeypatch,
    alias,
    provider_model,
    maximum,
    thinking,
):
    root, url, cli, requests, errors = actor_wire_service
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", url)
    monkeypatch.setenv("LIFEWORLD_PARTICIPANT_CLAUDE", cli)
    token = register_identity(
        root, trial="actor-wire-" + alias, principal="actor:default", model=alias
    )
    identity = identity_for_token(root, token)
    sessions = ParticipantSessions(root / "participants")
    turn_id = str(uuid4())
    body = {
        "actor_id": "fixture:authorized-clerk",
        "turn_id": turn_id,
        "system": "Use only record_fixture, then give the committed result. No other authority is granted.",
        "tools": [
            {
                "name": "record_fixture",
                "description": "Record one fixture action",
                "input_schema": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                    "additionalProperties": False,
                },
            }
        ],
        "input": "Record once and report the receipt.",
        "timeout_sec": 120,
    }
    committed = []
    try:
        async with asyncio.timeout(140):
            state = await sessions.begin(identity, token, body)
            while state["status"] == "running":
                for call in state["calls"]:
                    assert call["name"] == "record_fixture" and call["arguments"] == {
                        "value": "once"
                    }
                    assert not committed
                    committed.append(call["call_id"])
                    receipt = {"ok": True, "receipt": "fixture-committed-once"}
                    assert sessions.result(
                        identity, turn_id, call["call_id"], receipt
                    ) == {"accepted": True}
                    # Re-delivery acknowledges the same committed receipt.
                    assert sessions.result(
                        identity, turn_id, call["call_id"], receipt
                    ) == {"accepted": True}
                state = await sessions.poll(identity, turn_id)
            assert state["status"] == "completed", state.get("error")
            assert state["result"]["text"] == "The authorized action completed once."
            assert len(committed) == 1 and not errors
            assert await sessions.begin(identity, token, body) == state
        calls = requests[provider_model]
        assert len(calls) == 2
        assert all(call["max_tokens"] == maximum for call in calls)
        assert all(call.get("thinking") == thinking for call in calls)
        manifest = state["result"]["harness"]
        assert manifest["max_output_tokens"] == maximum
        assert manifest["context_window"] == 1048576
        assert manifest["thinking"] == thinking
        (root / (alias + "-evidence.json")).write_text(
            json.dumps(
                {
                    "alias": alias,
                    "provider_requests": len(calls),
                    "provider_max_tokens": maximum,
                    "provider_thinking": thinking,
                    "side_effect_count": len(committed),
                    "receipt_redelivery_idempotent": True,
                    "turn_redelivery_idempotent": True,
                    "only_authorized_tool_exposed": True,
                    "native_harness": manifest,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    finally:
        await sessions.close()
