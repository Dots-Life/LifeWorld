"""Explicit native Router acceptance against a local OpenAI HTTP provider."""

import asyncio
from collections import Counter
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace

import pytest
import yaml

from lifeworld.model_service.configuration import configured_models, prepare_service

pytestmark = pytest.mark.skipif(
    os.environ.get("LIFEWORLD_MODEL_ROUTER_TESTS") != "1",
    reason="explicit native Router HTTP acceptance with the proxy interpreter",
)
PROTOCOLS = ("chat", "messages", "responses")


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        state = self.server.state
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        content = body["messages"][-1]["content"]
        prompt = content if isinstance(content, str) else content[0]["text"]
        with state["lock"]:
            state["calls"][prompt] += 1
            state["models"].add(body["model"])
            attempt = state["calls"][prompt]
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        try:
            if prompt == "disconnect" and attempt == 1:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            status = int(prompt[6:]) if prompt.startswith("error:") else 200
            if (
                prompt.startswith("window:")
                and time.monotonic() < state["blocked_until"]
            ):
                status = 429
            if status != 200:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "error": {
                                "message": "explicit local provider rejection",
                                "type": "rate_limit_error"
                                if status == 429
                                else "invalid_request_error",
                            }
                        }
                    ).encode()
                )
                return
            time.sleep(state["delay"])
            response = {
                "id": "chatcmpl-local",
                "object": "chat.completion",
                "created": 1,
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "OK"},
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 10,
                    "total_tokens": 20,
                },
            }
            if body.get("stream"):
                chunks = [
                    {
                        **response,
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": "OK"},
                                "finish_reason": None,
                            }
                        ],
                        "usage": None,
                    },
                    {
                        **response,
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": None,
                    },
                    {**response, "object": "chat.completion.chunk", "choices": []},
                ]
                encoded = (
                    "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
                    + "data: [DONE]\n\n"
                ).encode()
            else:
                encoded = json.dumps(response).encode()
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "text/event-stream" if body.get("stream") else "application/json",
            )
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        finally:
            with state["lock"]:
                state["active"] -= 1


@pytest.fixture
def native_router(tmp_path, monkeypatch, request):
    import litellm

    # Router reset does not clear litellm.callbacks; otherwise a prior
    # fixture's strategy can receive this Router's accounting events.
    for name in (
        "callbacks",
        "input_callback",
        "success_callback",
        "failure_callback",
        "_async_success_callback",
        "_async_failure_callback",
    ):
        monkeypatch.setattr(litellm, name, [])
    monkeypatch.setenv("LIFEWORLD_LIMIT_TEST_KEY", "local-fixture-only")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    state = {
        "lock": threading.Lock(),
        "calls": Counter(),
        "models": set(),
        "active": 0,
        "peak": 0,
        "delay": 0.2,
        "blocked_until": 0,
    }
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    path = (
        Path(__file__).resolve().parents[1] / "configs/models/deepseek-v4.1-flash.yaml"
    )
    model = next(
        row
        for row in configured_models(path)
        if row["model_name"] == "deepseek-v4.1-flash"
    )
    model["litellm_params"].update(
        api_base=f"http://127.0.0.1:{server.server_port}/v1",
        api_key="os.environ/LIFEWORLD_LIMIT_TEST_KEY",
    )
    if hasattr(request, "param"):
        model["litellm_params"]["tpm"] = request.param
    prepare_service(
        tmp_path,
        [model],
        default_model=model["model_name"],
        litellm_revision="local-native-router-test",
    )
    config = yaml.safe_load((tmp_path / "litellm.yaml").read_text())
    router = litellm.Router(
        model_list=config["model_list"], **config["router_settings"]
    )
    try:
        yield router, state
    finally:
        router.reset()
        server.shutdown()
        server.server_close()
        thread.join()


async def call(router, protocol, prompt, *, stream=False, identity=None):
    shared = {"model": "deepseek-v4.1-flash", "stream": stream}
    if identity is not None:
        metadata_field = "metadata" if protocol == "chat" else "litellm_metadata"
        shared[metadata_field] = {"user_api_key_metadata": {"lifeworld_dump": identity}}
    if protocol == "chat":
        if stream:
            shared["stream_options"] = {"include_usage": True}
        return await router.acompletion(
            **shared, messages=[{"role": "user", "content": prompt}], max_tokens=32
        )
    if protocol == "messages":
        return await router.aanthropic_messages(
            **shared, messages=[{"role": "user", "content": prompt}], max_tokens=32
        )
    return await router.aresponses(
        **shared, input=[{"role": "user", "content": prompt}], max_output_tokens=32
    )


@pytest.mark.asyncio(loop_scope="module")
async def test_native_shared_concurrency_across_protocols(native_router):
    router, state = native_router
    async with asyncio.TaskGroup() as tasks:
        for protocol in PROTOCOLS:
            for index in range(2):
                tasks.create_task(
                    call(router, protocol, f"parallel:{protocol}:{index}")
                )
    assert sum(state["calls"].values()) == 6
    assert state["peak"] == 2


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("native_router", [50], indirect=True)
@pytest.mark.parametrize("stream", [False, True])
async def test_native_shared_usage_budget_across_protocols(
    native_router, monkeypatch, stream
):
    import litellm
    import litellm.router_strategy.lowest_tpm_rpm_v2 as strategy

    router, state = native_router
    # Hold only the explicit fixture's minute stable, so crossing a wall-clock
    # minute cannot make this shared-budget assertion flaky.
    monkeypatch.setattr(
        strategy,
        "get_utc_datetime",
        lambda: datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )
    deployment = router.model_list[0]
    usage_key = f"{deployment['model_info']['id']}:{deployment['litellm_params']['model']}:tpm:12-00"
    for index, protocol in enumerate(PROTOCOLS, 1):
        response = await call(router, protocol, "ok", stream=stream)
        if stream:
            async for _ in response:
                pass
        # Observe the actual native callback result, including prefix identity,
        # instead of assuming a fixed background logging delay.
        try:
            async with asyncio.timeout(5):
                while await router.cache.async_get_cache(key=usage_key) != index * 20:
                    await asyncio.sleep(0.01)
        except TimeoutError:
            actual = {
                key: value
                for key, value in router.cache.in_memory_cache.cache_dict.items()
                if ":tpm:" in key
            }
            pytest.fail(
                f"{protocol} stream={stream}: expected {index * 20} tokens in {usage_key}; actual {actual}"
            )
    assert state["calls"]["ok"] == 3
    # Provider prefixes are internal identity only; the wire model stays native.
    assert state["models"] == {"deepseek-v4.1-flash"}
    for protocol in PROTOCOLS:
        kwargs = (
            {"input": [{"role": "user", "content": "ok"}]}
            if protocol == "responses"
            else {"messages": [{"role": "user", "content": "ok"}]}
        )
        with pytest.raises(litellm.RateLimitError):
            await router.async_get_available_deployment(
                model="deepseek-v4.1-flash",
                request_kwargs=kwargs,
                messages=kwargs.get("messages"),
            )
    assert state["calls"]["ok"] == 3


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
async def test_native_permanent_http_errors_are_not_retried(native_router, status):
    router, state = native_router
    with pytest.raises(Exception) as caught:
        await call(router, "chat", f"error:{status}")
    assert getattr(caught.value, "status_code", None) == status
    assert state["calls"][f"error:{status}"] == 1


@pytest.mark.asyncio(loop_scope="module")
async def test_native_connection_error_recovery(native_router):
    router, state = native_router
    await call(router, "chat", "disconnect")
    assert state["calls"]["disconnect"] == 2


@pytest.mark.asyncio(loop_scope="module")
async def test_native_429_recovers_after_a_full_minute(native_router):
    router, state = native_router
    started = time.monotonic()
    state["blocked_until"] = started + 61
    async with asyncio.timeout(120), asyncio.TaskGroup() as tasks:
        for protocol in PROTOCOLS:
            tasks.create_task(call(router, protocol, "window:" + protocol))
    elapsed = time.monotonic() - started
    assert 61 <= elapsed < 120
    assert all(state["calls"]["window:" + protocol] > 2 for protocol in PROTOCOLS)


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("native_router", [50], indirect=True)
@pytest.mark.parametrize("agent_protocol", PROTOCOLS)
async def test_waiting_actor_uses_next_shared_quota_window_before_agent(
    native_router, monkeypatch, agent_protocol
):
    import litellm
    import litellm.router_strategy.lowest_tpm_rpm_v2 as strategy

    from lifeworld.model_service.scheduling import ActorAdmission, _identity

    router, state = native_router
    current_time = [datetime(2026, 9, 29, 8, 9, 57, tzinfo=timezone.utc)]
    monkeypatch.setattr(strategy, "get_utc_datetime", lambda: current_time[0])
    deployment = router.model_list[0]
    usage_key = f"{deployment['model_info']['id']}:{deployment['litellm_params']['model']}:tpm:08-09"
    for index in range(1, 4):
        await call(router, "chat", "prime")
        async with asyncio.timeout(5):
            while await router.cache.async_get_cache(key=usage_key) != index * 20:
                await asyncio.sleep(0.01)

    admitted = []

    class RecordingAdmission(ActorAdmission):
        async def async_pre_call_deployment_hook(self, kwargs, call_type):
            identity = _identity(kwargs)
            if identity is not None:
                admitted.append(identity["request_id"])
            return await super().async_pre_call_deployment_hook(kwargs, call_type)

    admission = RecordingAdmission()
    litellm.callbacks.append(admission)
    actor = {
        "trial": "fixture",
        "principal": "actor:default",
        "request_id": "actor-request",
        "model": "deepseek-v4.1-flash",
    }
    agent = {**actor, "principal": "agent", "request_id": "agent-request"}
    actor_key = SimpleNamespace(metadata={"lifeworld_dump": actor})
    await admission.async_pre_call_hook(actor_key, None, {}, "acompletion")
    async with asyncio.timeout(12), asyncio.TaskGroup() as tasks:
        actor_task = tasks.create_task(call(router, "chat", "actor", identity=actor))
        await asyncio.sleep(0.2)
        assert not actor_task.done()
        agent_task = tasks.create_task(
            call(router, agent_protocol, "agent", identity=agent)
        )
        await asyncio.sleep(0.2)
        assert not agent_task.done()
        assert state["calls"] == {"prime": 3}
        current_time[0] = datetime(2026, 9, 29, 8, 10, tzinfo=timezone.utc)

    assert admitted.index("actor-request") < admitted.index("agent-request")
    assert state["calls"]["actor"] == state["calls"]["agent"] == 1
    assert state["peak"] <= 2
