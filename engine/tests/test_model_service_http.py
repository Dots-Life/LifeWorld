"""Exercise standard LiteLLM HTTP hooks against a controlled local provider.

Run with the locked LiteLLM proxy interpreter; no task or formal trial is started.
"""

from __future__ import annotations

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from lifeworld.model_service.configuration import prepare_service
from lifeworld.model_service.dump import iter_calls, register_identity, usage_summary

ROOT = Path(__file__).resolve().parents[1]
REQUEST_LIMIT = 65536
pytestmark = pytest.mark.skipif(
    os.environ.get("LIFEWORLD_MODEL_HTTP_TESTS") != "1",
    reason="Run explicitly with LIFEWORLD_MODEL_HTTP_TESTS=1 and the locked LiteLLM interpreter",
)


class Provider(BaseHTTPRequestHandler):
    requests = []
    received_sizes = []
    retry_count = 0
    partial_count = {}
    slot_started = threading.Event()
    cancel_started = threading.Event()
    pending_started = threading.Event()

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        self.received_sizes.append(length)
        body = json.loads(self.rfile.read(length))
        if length > REQUEST_LIMIT:
            # Upstreams reject oversized bodies with an unspecific 400.
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {"error": {"message": "Error when parsing request"}}
                ).encode()
            )
            return
        self.requests.append(body)
        prompt = body["messages"][0]["content"]
        if isinstance(prompt, list):
            prompt = prompt[0]["text"]
        if prompt.startswith("namespace-"):
            return self.namespace_reply(body)
        if prompt.startswith("partial-retry-"):
            self.partial_count[prompt] = self.partial_count.get(prompt, 0) + 1
        if prompt == "retry":
            type(self).retry_count += 1
            if type(self).retry_count == 1:
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("retry-after", "0")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {
                                "type": "rate_limit_error",
                                "message": "injected transient rate limit",
                            },
                        }
                    ).encode()
                )
                return
        if prompt == "fail":
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": "injected invalid request",
                        },
                    }
                ).encode()
            )
            return
        if prompt == "hold-slot":
            self.slot_started.set()
        if prompt == "pending":
            self.pending_started.set()
        if prompt in {"pending", "hold-slot"}:
            time.sleep(3)
        if self.path.endswith("/chat/completions"):
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "text/event-stream" if body.get("stream") else "application/json",
            )
            self.end_headers()
            response = {
                "id": "chatcmpl-local",
                "model": "local",
                "created": 1,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 11,
                    "completion_tokens": 2,
                    "total_tokens": 13,
                },
            }
            if body.get("stream"):
                response["object"] = "chat.completion.chunk"
                response["choices"][0]["delta"] = response["choices"][0].pop("message")
                self.wfile.write(
                    ("data: " + json.dumps(response) + "\n\ndata: [DONE]\n\n").encode()
                )
            else:
                self.wfile.write(json.dumps(response).encode())
            return
        message = {
            "id": "msg_local",
            "type": "message",
            "role": "assistant",
            "model": "local",
            "content": [{"type": "text", "text": "OK"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {
                "input_tokens": 11,
                "output_tokens": 2,
                "cache_read_input_tokens": 5,
                "cache_creation_input_tokens": 3,
            },
        }
        self.send_response(200)
        self.send_header(
            "Content-Type",
            "text/event-stream" if body.get("stream") else "application/json",
        )
        self.end_headers()
        try:
            if prompt == "empty-stream":
                return
            if not body.get("stream"):
                self.wfile.write(json.dumps(message).encode())
                return
            events = [
                {
                    "type": "message_start",
                    "message": {
                        **message,
                        "content": [],
                        "stop_reason": None,
                        "usage": {**message["usage"], "output_tokens": 0},
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "OK"},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 2},
                },
                {"type": "message_stop"},
            ]
            for index, event in enumerate(events):
                if (
                    prompt == "premature-eof"
                    or (
                        prompt.startswith("partial-retry-")
                        and self.partial_count[prompt] == 1
                    )
                ) and index == 3:
                    return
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
                if prompt == "cancel" and index == 1:
                    self.cancel_started.set()
                    time.sleep(3)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def namespace_reply(self, body):
        chat = self.path.endswith("/chat/completions")
        tools = [tool.get("function", tool) for tool in body["tools"]]
        names = [tool["name"] for tool in tools]
        if "namespace-undeclared" in json.dumps(body["messages"]):
            names = ["mcp__cua_desktop__edit_file"]
        choice = body.get("tool_choice")
        if isinstance(choice, dict) and choice.get("type") in {"function", "tool"}:
            names = [choice.get("function", choice)["name"]]
        calls = [
            {
                "id": f"call-ns-{index}",
                "type": "function",
                "function": {"name": name, "arguments": '{"ok":true}'},
            }
            for index, name in enumerate(names)
        ]
        self.send_response(200)
        self.send_header(
            "Content-Type",
            "text/event-stream" if body.get("stream") else "application/json",
        )
        self.end_headers()
        if chat:
            response = {
                "id": "chatcmpl-namespace",
                "model": "local",
                "created": 1,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": calls,
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {
                    "prompt_tokens": 11,
                    "completion_tokens": 2,
                    "total_tokens": 13,
                },
            }
            if body.get("stream"):
                for index, call in enumerate(calls):
                    name = call["function"]["name"]
                    for fragment_index, fragment in enumerate((name[:3], name[3:])):
                        delta = {
                            "index": index,
                            "function": {
                                "name": fragment,
                                "arguments": ""
                                if fragment_index == 0
                                else '{"ok":true}',
                            },
                        }
                        if fragment_index == 0:
                            delta.update(id=call["id"], type="function")
                        chunk = {
                            **response,
                            "object": "chat.completion.chunk",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"tool_calls": [delta]},
                                    "finish_reason": None,
                                }
                            ],
                        }
                        self.wfile.write(
                            ("data: " + json.dumps(chunk) + "\n\n").encode()
                        )
                terminal = {
                    **response,
                    "object": "chat.completion.chunk",
                    "choices": [
                        {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
                    ],
                }
                self.wfile.write(
                    ("data: " + json.dumps(terminal) + "\n\ndata: [DONE]\n\n").encode()
                )
            else:
                self.wfile.write(json.dumps(response).encode())
            return
        message = {
            "id": "msg_namespace",
            "type": "message",
            "role": "assistant",
            "model": "local",
            "content": [
                {
                    "type": "tool_use",
                    "id": call["id"],
                    "name": call["function"]["name"],
                    "input": {"ok": True},
                }
                for call in calls
            ],
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 11, "output_tokens": 2},
        }
        if not body.get("stream"):
            self.wfile.write(json.dumps(message).encode())
            return
        events = [
            {
                "type": "message_start",
                "message": {**message, "content": [], "stop_reason": None},
            }
        ]
        for index, block in enumerate(message["content"]):
            events.extend(
                [
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {**block, "input": {}},
                    },
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": '{"ok":true}',
                        },
                    },
                    {"type": "content_block_stop", "index": index},
                ]
            )
        events.extend(
            [
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 2},
                },
                {"type": "message_stop"},
            ]
        )
        for event in events:
            self.wfile.write(
                (
                    "event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n"
                ).encode()
            )


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    root = tmp_path_factory.mktemp("litellm-http")
    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    model = {
        "model_name": "local",
        "litellm_params": {
            "model": "anthropic/local",
            "api_base": f"http://127.0.0.1:{provider.server_port}",
            "api_key": "os.environ/LOCAL_PROVIDER_KEY",
            "max_parallel_requests": 1,
        },
        "model_info": {
            "supported_endpoints": [
                "/v1/messages",
                "/v1/chat/completions",
                "/v1/responses",
            ],
            "max_request_bytes": REQUEST_LIMIT,
        },
    }
    from copy import deepcopy

    openai_model = deepcopy(model)
    openai_model["model_name"] = "local-openai"
    openai_model["litellm_params"].update(
        model="custom_openai/local",
        api_base=f"http://127.0.0.1:{provider.server_port}/v1",
    )
    deepseek_model = deepcopy(model)
    deepseek_model["model_name"] = "local-deepseek"
    deepseek_model["litellm_params"]["model"] = "deepseek/local"
    deepseek_model["model_info"].pop("max_request_bytes")
    actor_model = deepcopy(openai_model)
    actor_model["model_name"] = "local-actor"
    actor_model["litellm_params"]["extra_body"] = {"thinking": {"type": "disabled"}}
    prepare_service(
        root,
        [model, openai_model, deepseek_model, actor_model],
        default_model="local",
        litellm_revision="fixture",
    )
    # Test-only slow storage injection, using the ordinary callback interface.
    # This also covers LiteLLM invoking the provider callback synchronously on
    # its event loop: a blocking write there would stall the health request.
    with (root / "hooks.py").open("a") as hooks:
        hooks.write(
            "\nimport time\nfrom pathlib import Path\n"
            "from lifeworld.model_service import callback\n"
            "_append = callback.append_event\n"
            "def controlled_append(*args, **kwargs):\n"
            "    messages = kwargs.get('request', {}).get('messages', [])\n"
            "    if messages and messages[0].get('content') == 'slow-disk':\n"
            "        marker = Path(__file__).parent / 'slow-write-started'\n"
            "        marker.touch()\n"
            "        time.sleep(2)\n"
            "    return _append(*args, **kwargs)\n"
            "callback.append_event = controlled_append\n"
        )
    env = {
        **os.environ,
        "LOCAL_PROVIDER_KEY": "local-fixture-only",
        "LIFEWORLD_MODEL_GATEWAY_STATE": str(root),
        "PYTHONPATH": str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""),
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    }
    logfile = (root / "service.log").open("w")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "lifeworld.model_service.supervisor",
            "--workers",
            "4",
            "--config",
            str(root / "litellm.yaml"),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        stdout=logfile,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(timeout=1, trust_env=False) as client:
            # The pinned proxy imports thousands of files from the shared volume.
            for _ in range(360):
                if process.poll() is not None:
                    pytest.fail(f"LiteLLM exited; log: {root / 'service.log'}")
                try:
                    if client.get(url + "/health/liveliness").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.5)
            else:
                pytest.fail(f"LiteLLM not ready; log: {root / 'service.log'}")
        yield root, url
    finally:
        process.terminate()
        process.wait(timeout=45)
        logfile.close()
        provider.shutdown()


@pytest.mark.parametrize(
    "route,payload",
    [
        (
            "/v1/messages",
            {
                "tools": [{"type": "web_search_20250305", "name": "web_search"}],
                "messages": [{"role": "user", "content": "search"}],
                "max_tokens": 20,
            },
        ),
        (
            "/v1/responses",
            {
                "tools": [{"type": "web_search", "external_web_access": True}],
                "input": "search",
            },
        ),
        (
            "/v1/chat/completions",
            {
                "web_search_options": {},
                "messages": [{"role": "user", "content": "search"}],
            },
        ),
    ],
)
def test_hosted_search_http_fails_before_any_provider_call(service, route, payload):
    root, url = service
    trial = "unsupported-search-" + route.rsplit("/", 1)[-1]
    token = register_identity(
        root, trial=trial, principal="agent", model="local-openai"
    )
    count = len(Provider.requests)
    response = httpx.post(
        url + route,
        headers={"Authorization": "Bearer " + token},
        json={"model": "local-openai", **payload},
        timeout=30,
        trust_env=False,
    )
    assert response.status_code == 400, response.text
    assert "unsupported_model_capability" in response.text
    assert len(Provider.requests) == count
    calls = list(iter_calls(root, trial))
    assert len(calls) == 1
    assert [row["kind"] for row in calls[0]["events"]] == ["request", "failure"]


def test_actor_thinking_policy_reaches_provider_through_messages_translation(service):
    root, url = service
    token = register_identity(
        root, trial="short-actor-policy", principal="actor:default", model="local-actor"
    )
    response = httpx.post(
        url + "/v1/messages",
        headers={"Authorization": "Bearer " + token},
        json={
            "model": "local-actor",
            "max_tokens": 2048,
            "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": "short-actor-policy"}],
        },
        timeout=10,
        trust_env=False,
    )
    assert response.status_code == 200
    assert Provider.requests[-1]["thinking"] == {"type": "disabled"}
    assert Provider.requests[-1]["max_tokens"] == 2048


@pytest.mark.parametrize("principal", ["agent", "actor:default"])
def test_messages_dump_and_faults(service, principal):
    root, url = service
    trial = "http-check-" + principal.replace(":", "-")
    token = register_identity(root, trial=trial, principal=principal, model="local")
    headers = {"Authorization": "Bearer " + token}
    with httpx.Client(timeout=10, trust_env=False, headers=headers) as client:
        missing = client.post(
            url + "/v1/messages", json={}, headers={"Authorization": ""}
        )
        assert missing.status_code == 401
        malformed = client.post(
            url + "/v1/messages",
            content="{",
            headers={"Content-Type": "application/json"},
        )
        assert malformed.status_code == 400
        denied = client.post(url + "/key/generate", json={})
        assert denied.status_code == 403
        denied = client.post(url + "/v1/messages", json={"model": "other"})
        assert denied.status_code == 403
        for streaming in (False, True):
            payload = {
                "model": "local",
                "max_tokens": 32,
                "stream": streaming,
                "metadata": {"user_id": "native-client-identity"},
                "messages": [{"role": "user", "content": "ok"}],
            }
            result = client.post(url + "/v1/messages", json=payload)
            assert result.status_code == 200, result.text
            assert "OK" in result.text
        failed = client.post(
            url + "/v1/messages",
            json={
                "model": "local",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "fail"}],
            },
        )
        assert failed.status_code == 400
        for prompt in ("cancel", "pending"):
            started = (
                Provider.cancel_started
                if prompt == "cancel"
                else Provider.pending_started
            )
            started.clear()
            payload = {
                "model": "local",
                "max_tokens": 32,
                "stream": True,
                "messages": [{"role": "user", "content": prompt}],
            }

            async def cancel_after_admission():
                async with httpx.AsyncClient(
                    timeout=10, trust_env=False, headers=headers
                ) as cancelling:
                    request = asyncio.create_task(
                        cancelling.post(url + "/v1/messages", json=payload)
                    )
                    try:
                        async with asyncio.timeout(10):
                            while True:
                                observed = await asyncio.to_thread(
                                    lambda: list(iter_calls(root, trial))
                                )
                                admitted = next(
                                    (
                                        call
                                        for call in observed
                                        if call["raw"]["messages"][0]["content"]
                                        == prompt
                                    ),
                                    None,
                                )
                                if (
                                    started.is_set()
                                    and admitted
                                    and admitted["provider_attempts"]
                                    and (
                                        prompt == "pending"
                                        or any(
                                            event["kind"] == "provider_response_headers"
                                            for event in admitted["events"]
                                        )
                                    )
                                ):
                                    break
                                assert not request.done(), (
                                    "Provider completed before cancellation boundary"
                                )
                                await asyncio.sleep(0.01)
                    finally:
                        request.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await request

            asyncio.run(cancel_after_admission())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        calls = list(iter_calls(root, trial))
        if len(calls) == 5 and all(call["state"] != "pending" for call in calls):
            break
        time.sleep(0.1)
    assert len(calls) == 5
    by_prompt = {call["raw"]["messages"][0]["content"]: call for call in calls}
    assert len([call for call in calls if call["state"] == "success"]) == 2, [
        (call["raw"]["messages"][0]["content"], call["state"]) for call in calls
    ]
    assert by_prompt["fail"]["state"] == "failure"
    assert by_prompt["pending"]["state"] == "cancelled"
    assert by_prompt["cancel"]["state"] == "cancelled"
    cancelled = by_prompt["cancel"]
    closed = [
        event
        for event in cancelled["provider_responses"]
        if event["kind"] == "provider_response_closed"
    ]
    assert len(closed) == 1
    assert closed[0]["delivery"] == "rejected"
    assert closed[0]["terminal"] is False
    assert closed[0]["error"]["category"] == "client_cancelled"
    assert closed[0]["error"]["retryable"] is False
    assert any(
        event["kind"] == "provider_response_headers" and event["status_code"] == 200
        for event in cancelled["events"]
    )
    assert not any(
        event["kind"] in {"stream", "stream_bytes"} for event in cancelled["events"]
    )
    successful_stream = next(
        call
        for call in calls
        if call["state"] == "success" and call["raw"].get("stream")
    )
    committed = [
        event
        for event in successful_stream["provider_responses"]
        if event["kind"] == "provider_response_closed"
    ]
    assert len(committed) == 1
    assert committed[0]["delivery"] == "admitted"
    assert committed[0]["terminal"] is True
    assert committed[0]["error"] is None
    for call in calls:
        assert call["provider_attempts"], call["events"]
        assert call["provider_attempts"][0]["request"]["model"] == "local"
    measured = [call for call in calls if call["state"] == "success"]
    assert all(
        call["usage"]
        == {
            "input_tokens": 11,
            "cache_read_tokens": 5,
            "cache_creation_tokens": 3,
            "output_tokens": 2,
        }
        for call in measured
    )
    summary = usage_summary(root, trial)
    if principal != "agent":
        assert summary["requests"] == summary["output_tokens"] == 0
        return
    assert summary["output_tokens"] == 4
    assert summary["unknown_requests"] == 3
    assert not summary["usage_complete"]
    assert summary["cost_usd"] is None
    assert not summary["cost_complete"]


def test_standard_retry_and_client_protocols(service):
    root, url = service
    token = register_identity(
        root, trial="retry-check", principal="agent", model="local"
    )
    headers = {"Authorization": "Bearer " + token}
    with httpx.Client(timeout=30, trust_env=False, headers=headers) as client:
        retry = client.post(
            url + "/v1/messages",
            json={
                "model": "local",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "retry"}],
            },
        )
        assert retry.status_code == 200, retry.text
        for endpoint in ("/v1/chat/completions", "/v1/responses"):
            body = {
                "model": "local",
                "stream": True,
                "metadata": {"user_id": "native-client-identity"},
            }
            if endpoint.endswith("/responses"):
                body.update(input="ok", max_output_tokens=32)
            else:
                body.update(
                    messages=[{"role": "user", "content": "ok"}],
                    max_tokens=32,
                    stream_options={"include_usage": True},
                )
            response = client.post(url + endpoint, json=body)
            assert response.status_code == 200, response.text
            assert "OK" in response.text
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        calls = list(iter_calls(root, "retry-check"))
        if len(calls) == 3 and all(call["state"] == "success" for call in calls):
            break
        time.sleep(0.1)
    assert len(calls) == 3
    retried = next(call for call in calls if call["route"] == "/v1/messages")
    assert len(retried["provider_attempts"]) == 2, retried["events"]
    summary = usage_summary(root, "retry-check")
    assert summary["unmeasured_provider_attempts"] == 1
    assert not summary["usage_complete"]
    assert any(event["kind"] == "provider_failure" for event in retried["events"])
    assert all(
        call["state"] == "success" and call["usage"]["output_tokens"] == 2
        for call in calls
    ), [(call["route"], call["state"], call["usage"]) for call in calls]
    assert all(call["provider_attempts"] for call in calls)


def test_actor_admission_preserves_each_http_protocol(service):
    root, url = service
    token = register_identity(
        root, trial="actor-protocols", principal="actor:default", model="local"
    )
    with httpx.Client(
        timeout=10, trust_env=False, headers={"Authorization": "Bearer " + token}
    ) as client:
        for endpoint in ("/v1/messages", "/v1/chat/completions", "/v1/responses"):
            for streaming in (False, True):
                body = {"model": "local", "stream": streaming}
                if endpoint.endswith("/responses"):
                    body.update(input="ok", max_output_tokens=32)
                else:
                    body.update(
                        messages=[{"role": "user", "content": "ok"}], max_tokens=32
                    )
                response = client.post(url + endpoint, json=body)
                assert response.status_code == 200, (endpoint, response.text)
                assert "OK" in response.text
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        calls = list(iter_calls(root, "actor-protocols"))
        if len(calls) == 6 and all(call["state"] == "success" for call in calls):
            break
        time.sleep(0.1)
    assert len(calls) == 6
    assert all(
        call["state"] == "success" and call["provider_attempts"] for call in calls
    )


def test_actor_disconnect_while_queued_releases_waiting_agent(service):
    root, url = service
    agent = register_identity(
        root, trial="admission-agent", principal="agent", model="local"
    )
    actor = register_identity(
        root, trial="admission-actor", principal="actor:default", model="local"
    )

    def request(token, prompt, timeout=10):
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            return client.post(
                url + "/v1/chat/completions",
                headers={"Authorization": "Bearer " + token},
                json={
                    "model": "local",
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 32,
                },
            )

    Provider.slot_started.clear()
    with ThreadPoolExecutor(max_workers=3) as executor:
        active = executor.submit(request, agent, "hold-slot")
        assert Provider.slot_started.wait(5)
        cancelled = executor.submit(request, actor, "queued-actor", 1)
        deadline = time.monotonic() + 5
        while not any(
            event["kind"] == "request"
            for call in iter_calls(root, "admission-actor")
            for event in call["events"]
        ):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        waiting = executor.submit(request, agent, "queued-agent")
        with pytest.raises(httpx.ReadTimeout):
            cancelled.result(timeout=5)
        assert active.result(timeout=10).status_code == 200
        assert waiting.result(timeout=10).status_code == 200
    calls = list(iter_calls(root, "admission-actor"))
    assert len(calls) == 1
    assert calls[0]["state"] == "cancelled"
    assert calls[0]["provider_attempts"] == []


@pytest.mark.parametrize("model_name", ["local", "local-openai"])
def test_oversized_provider_request_is_a_standard_413(service, model_name):
    root, url = service
    token = register_identity(
        root, trial="size-check-" + model_name, principal="agent", model=model_name
    )
    text = "x" * (REQUEST_LIMIT + 1)
    with httpx.Client(
        timeout=30, trust_env=False, headers={"Authorization": "Bearer " + token}
    ) as client:
        for endpoint in ("/v1/messages", "/v1/chat/completions", "/v1/responses"):
            for streaming in (False, True):
                body = {"model": model_name, "stream": streaming}
                if endpoint.endswith("/responses"):
                    body.update(input=text, max_output_tokens=32)
                else:
                    body.update(
                        messages=[{"role": "user", "content": text}], max_tokens=32
                    )
                before = len(Provider.received_sizes)
                response = client.post(url + endpoint, json=body)
                assert len(Provider.received_sizes) == before
                if streaming and endpoint.endswith("/responses"):
                    assert response.status_code == 200
                    assert '"code": "context_length_exceeded"' in response.text
                    assert '"status": "failed"' in response.text
                else:
                    assert response.status_code == 413, (endpoint, response.text)
                    assert "request_too_large" in response.text
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        calls = list(iter_calls(root, "size-check-" + model_name))
        if len(calls) == 6 and all(call["state"] == "failure" for call in calls):
            break
        time.sleep(0.1)
    assert len(calls) == 6
    for call in calls:
        failure = next(e for e in call["events"] if e["kind"] == "failure")
        assert failure["provider_request_bytes"] > REQUEST_LIMIT
        wire = [e for e in call["events"] if e["kind"] == "provider_wire_request"]
        assert wire and not wire[-1]["admitted"]
        assert wire[-1]["measurement"] == "httpx_encoded_body"
        assert wire[-1]["provider_request_bytes"] == failure["provider_request_bytes"]


def test_fragmented_sse_decoding_keeps_source_events():
    from lifeworld.model_service.callback import StreamEvents

    decoder = StreamEvents()
    assert decoder.feed('data: {"type":"message_stop"}\r') == []
    assert decoder.feed("\n\r") == []
    assert decoder.feed("\n") == [{"type": "message_stop"}]
    assert decoder.feed("data: not-json\n\n") == []
    assert decoder.invalid
    assert decoder.feed("data: [DONE]\n\n") == []
    assert decoder.done


def test_health_responsive_during_provider_dump_write(service):
    from concurrent.futures import ThreadPoolExecutor

    root, url = service
    token = register_identity(root, trial="slow-http", principal="agent", model="local")
    headers = {"Authorization": "Bearer " + token}

    def request():
        with httpx.Client(timeout=10, trust_env=False, headers=headers) as client:
            return client.post(
                url + "/v1/messages",
                json={
                    "model": "local",
                    "max_tokens": 32,
                    "stream": True,
                    "messages": [{"role": "user", "content": "slow-disk"}],
                },
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(request)
        deadline = time.monotonic() + 5
        while not (root / "slow-write-started").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        with httpx.Client(timeout=0.5, trust_env=False) as client:
            assert client.get(url + "/health/liveliness").status_code == 200
        assert not pending.done(), "write must still be in flight during health probe"
        response = pending.result(timeout=10)
        assert response.status_code == 200, response.text
    calls = list(iter_calls(root, "slow-http"))
    assert len(calls) == 1
    assert calls[0]["state"] == "success"
    kinds = [event["kind"] for event in calls[0]["events"]]
    assert (
        kinds.index("request") < kinds.index("provider_request") < kinds.index("stream")
    )
    assert kinds.index("stream") < kinds.index("stream_closed")


def test_native_anthropic_eof_is_rejected_by_the_real_sdk(service):
    from anthropic import Anthropic, APIError

    root, url = service
    trial = "native-eof"
    token = register_identity(root, trial=trial, principal="agent", model="local")
    with Anthropic(base_url=url, api_key=token, max_retries=0) as client:
        with pytest.raises(APIError, match="upstream_premature_eof"):
            with client.messages.stream(
                model="local",
                max_tokens=32,
                messages=[{"role": "user", "content": "premature-eof"}],
            ) as stream:
                stream.get_final_message()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        calls = list(iter_calls(root, trial))
        if calls and calls[0]["state"] == "failure":
            break
        time.sleep(0.05)
    assert len(calls) == 1
    call = calls[0]
    assert call["state"] == "failure"
    assert call["error"]["category"] == "upstream_premature_eof"
    assert call["provider_responses"]
    assert all(
        row["delivery"] == "rejected"
        and row["error"]["category"] == "upstream_premature_eof"
        for row in call["provider_responses"]
    )


@pytest.mark.parametrize("principal", ["agent", "actor:default"])
@pytest.mark.parametrize("model", ["local", "local-deepseek"])
def test_native_response_recovers_before_sdk_consumes_partial_stream(
    service, principal, model
):
    from anthropic import Anthropic

    root, url = service
    trial = "message-admission-" + principal.replace(":", "-") + "-" + model
    token = register_identity(root, trial=trial, principal=principal, model=model)
    prompt = "partial-retry-" + principal.replace(":", "-") + "-" + model
    with Anthropic(base_url=url, api_key=token, max_retries=0) as client:
        with client.messages.stream(
            model=model, max_tokens=32, messages=[{"role": "user", "content": prompt}]
        ) as stream:
            result = stream.get_final_message()
    assert result.content[0].text == "OK"  # Never the concatenated partial OK + OK.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        calls = list(iter_calls(root, trial))
        if calls and calls[0]["state"] == "success":
            break
        time.sleep(0.05)
    assert len(calls) == 1 and calls[0]["state"] == "success"
    assert Provider.partial_count[prompt] == 2
    closed = calls[0]["provider_responses"]
    assert [row["delivery"] for row in closed] == ["rejected", "admitted"]
    assert closed[0]["error"]["category"] == "upstream_premature_eof"
    starts = [
        row for row in calls[0]["events"] if row["kind"] == "provider_response_start"
    ]
    assert starts[0]["request_sha256"] == starts[1]["request_sha256"]
    assert any(row["kind"] == "provider_wire_request" for row in calls[0]["events"])


def test_empty_provider_stream_returns_retryable_status(service):
    root, url = service
    token = register_identity(
        root, trial="empty-http", principal="actor:default", model="local"
    )
    with httpx.Client(timeout=15, trust_env=False) as client:
        response = client.post(
            url + "/v1/messages",
            headers={"Authorization": "Bearer " + token},
            json={
                "model": "local",
                "max_tokens": 32,
                "stream": True,
                "messages": [{"role": "user", "content": "empty-stream"}],
            },
        )
    assert response.status_code == 502, response.text


def test_custom_openai_admission_preserves_normal_protocol_requests(service):
    root, url = service
    token = register_identity(
        root, trial="wire-pass", principal="agent", model="local-openai"
    )
    sizes = []
    with httpx.Client(
        timeout=30, trust_env=False, headers={"Authorization": "Bearer " + token}
    ) as client:
        for endpoint in ("/v1/messages", "/v1/chat/completions", "/v1/responses"):
            for streaming in (False, True):
                body = {"model": "local-openai", "stream": streaming}
                if endpoint.endswith("/responses"):
                    body.update(input="你好，核对原件。", max_output_tokens=32)
                else:
                    body.update(
                        messages=[{"role": "user", "content": "你好，核对原件。"}],
                        max_tokens=32,
                    )
                response = client.post(url + endpoint, json=body)
                assert response.status_code == 200, (endpoint, response.text)
                assert "OK" in response.text
                sizes.append(Provider.received_sizes[-1])
    calls = list(iter_calls(root, "wire-pass"))
    wire = [
        e
        for call in calls
        for e in call["events"]
        if e["kind"] == "provider_wire_request"
    ]
    assert len(wire) == 6 and all(e["admitted"] for e in wire)
    assert sorted(e["provider_request_bytes"] for e in wire) == sorted(sizes)


@pytest.mark.parametrize("model_name", ["local", "local-openai", "local-deepseek"])
@pytest.mark.parametrize("streaming", [False, True])
def test_responses_namespaces_preserve_provider_tools_calls_and_history(
    service, model_name, streaming
):
    from lifeworld.model_service.stream_protocol import StreamEvents

    root, url = service
    trial = f"namespace-{model_name}-{streaming}"
    token = register_identity(root, trial=trial, principal="agent", model=model_name)
    leaf = {
        "type": "function",
        "name": "inspect",
        "description": "Inspect",
        "parameters": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
    }
    tools = [
        leaf,
        *[
            {
                "type": "namespace",
                "name": name,
                "description": "Real application",
                "tools": [leaf],
            }
            for name in ("desktop", "business")
        ],
    ]
    body = {
        "model": model_name,
        "input": [{"role": "user", "content": "namespace-roundtrip"}],
        "tools": tools,
        "stream": streaming,
    }
    with httpx.Client(
        timeout=30, trust_env=False, headers={"Authorization": "Bearer " + token}
    ) as client:
        response = client.post(url + "/v1/responses", json=body)
        assert response.status_code == 200, response.text
        if streaming:
            decoder = StreamEvents()
            events = decoder.feed(response.text)
            decoder.finish()
            completed = next(
                event["response"]
                for event in events
                if event["type"] == "response.completed"
            )
            for kind in ("response.output_item.added", "response.output_item.done"):
                emitted = [
                    event["item"]
                    for event in events
                    if event["type"] == kind
                    and event["item"]["type"] == "function_call"
                ]
                assert {(item.get("namespace"), item["name"]) for item in emitted} == {
                    (None, "inspect"),
                    ("desktop", "inspect"),
                    ("business", "inspect"),
                }
        else:
            completed = response.json()
        calls = [
            item for item in completed["output"] if item["type"] == "function_call"
        ]
        assert {(item.get("namespace"), item["name"]) for item in calls} == {
            (None, "inspect"),
            ("desktop", "inspect"),
            ("business", "inspect"),
        }
        assert completed["tools"] == tools
        provider = Provider.requests[-1]
        assert {tool.get("function", tool)["name"] for tool in provider["tools"]} == {
            "inspect",
            "desktop__inspect",
            "business__inspect",
        }
        followup = {
            **body,
            "input": body["input"]
            + calls
            + [
                {
                    "type": "function_call_output",
                    "call_id": item["call_id"],
                    "output": "observed",
                }
                for item in calls
            ],
            "tool_choice": {
                "type": "function",
                "namespace": "business",
                "name": "inspect",
            },
            "stream": False,
        }
        reply = client.post(url + "/v1/responses", json=followup)
        assert reply.status_code == 200, reply.text
        next_calls = [
            item for item in reply.json()["output"] if item["type"] == "function_call"
        ]
        assert [(item["namespace"], item["name"]) for item in next_calls] == [
            ("business", "inspect")
        ]
        provider_history = json.dumps(Provider.requests[-1]["messages"])
        assert "desktop__inspect" in provider_history
        assert "business__inspect" in provider_history
        assert "observed" in provider_history
    evidence = list(iter_calls(root, trial))
    assert (
        next(event for event in evidence[0]["events"] if event["kind"] == "request")[
            "raw"
        ]["tools"]
        == tools
    )


def test_namespace_gateway_rejects_ambiguous_definitions_before_provider(service):
    root, url = service
    token = register_identity(
        root, trial="namespace-ambiguous", principal="agent", model="local-openai"
    )
    leaf = {"type": "function", "name": "inspect", "parameters": {"type": "object"}}
    before = len(Provider.requests)
    with httpx.Client(
        timeout=10, trust_env=False, headers={"Authorization": "Bearer " + token}
    ) as client:
        response = client.post(
            url + "/v1/responses",
            json={
                "model": "local-openai",
                "input": "namespace-reject",
                "tools": [
                    {
                        "type": "namespace",
                        "name": "desktop",
                        "description": "Desktop",
                        "tools": [leaf, leaf],
                    }
                ],
            },
        )
    assert response.status_code == 400, response.text
    assert len(Provider.requests) == before


def test_namespace_gateway_concurrent_request_maps_are_isolated(service):
    root, url = service

    def invoke(namespace):
        token = register_identity(
            root,
            trial="namespace-concurrent-" + namespace,
            principal="agent",
            model="local-openai",
        )
        tool = {
            "type": "namespace",
            "name": namespace,
            "description": "Application",
            "tools": [
                {
                    "type": "function",
                    "name": "inspect",
                    "parameters": {"type": "object"},
                }
            ],
        }
        with httpx.Client(
            timeout=20, trust_env=False, headers={"Authorization": "Bearer " + token}
        ) as client:
            response = client.post(
                url + "/v1/responses",
                json={
                    "model": "local-openai",
                    "input": "namespace-concurrent",
                    "tools": [tool],
                },
            )
        assert response.status_code == 200, response.text
        calls = [
            item
            for item in response.json()["output"]
            if item["type"] == "function_call"
        ]
        assert [(item["namespace"], item["name"]) for item in calls] == [
            (namespace, "inspect")
        ]

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(invoke, ["desktop", "business"]))


@pytest.mark.parametrize("model_name", ["local", "local-openai", "local-deepseek"])
@pytest.mark.parametrize("streaming", [False, True])
def test_responses_undeclared_tool_keeps_generic_gateway_evidence(
    service, model_name, streaming
):
    root, url = service
    trial = f"namespace-rejection-{model_name}-{streaming}"
    token = register_identity(root, trial=trial, principal="agent", model=model_name)
    tools = [
        {
            "type": "namespace",
            "name": "mcp__cua_desktop",
            "description": "Desktop",
            "tools": [
                {
                    "type": "function",
                    "name": "key",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
        }
    ]
    with httpx.Client(timeout=30, trust_env=False) as client:
        response = client.post(
            url + "/v1/responses",
            headers={"Authorization": "Bearer " + token},
            json={
                "model": model_name,
                "input": [{"role": "user", "content": "namespace-undeclared"}],
                "tools": tools,
                "stream": streaming,
            },
        )
    if streaming:
        assert "response.completed" not in response.text
        assert '"error"' in response.text
    else:
        assert response.status_code == 502, response.text
    calls = list(iter_calls(root, trial))
    assert len(calls) == 1
    call = calls[0]
    assert call["state"] == "failure"
    assert call["error"]["category"] == "model_output_tool_rejection"
    assert call["error"]["stage"] == "namespace"
    event = call["model_output_rejection"]
    assert event["error"]["name"] == "mcp__cua_desktop__edit_file"
    assert event["mapping"]["declared_provider_names"] == ["mcp__cua_desktop__key"]
    assert event["provider_output"]
    assert call["provider_attempts"]
