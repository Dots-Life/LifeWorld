"""Exercise model additions in two live workers with one shared admission owner.

Explicit local provider fixture only; no formal Trial or production model changes.
Run with the locked proxy interpreter and LIFEWORLD_MODEL_HTTP_TESTS=1.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest

from lifeworld.model_service.configuration import model_digest, prepare_service
from lifeworld.model_service.dump import register_identity


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    os.environ.get("LIFEWORLD_MODEL_HTTP_TESTS") != "1",
    reason="Requires explicit local model HTTP integration run",
)


class Provider(BaseHTTPRequestHandler):
    requests = []
    credentials = []
    held = threading.Event()
    release = threading.Event()

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.append(body)
        self.credentials.append((body["model"], self.headers.get("Authorization")))
        prompt = body["messages"][0]["content"]
        response = {
            "id": "chatcmpl-hotload-fixture",
            "created": 1,
            "model": body["model"],
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "OK:" + prompt},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
        }
        self.send_response(200)
        self.send_header(
            "Content-Type",
            "text/event-stream" if body.get("stream") else "application/json",
        )
        self.send_header("Connection", "close")
        self.end_headers()
        if not body.get("stream"):
            self.wfile.write(json.dumps(response).encode())
            return
        response["object"] = "chat.completion.chunk"
        choice = response["choices"][0]
        choice["delta"] = choice.pop("message")
        choice["finish_reason"] = None
        self.wfile.write(("data: " + json.dumps(response) + "\n\n").encode())
        self.wfile.flush()
        if prompt == "held-old-request":
            self.held.set()
            if not self.release.wait(45):
                return
        choice["delta"] = {}
        choice["finish_reason"] = "stop"
        self.wfile.write(
            ("data: " + json.dumps(response) + "\n\ndata: [DONE]\n\n").encode()
        )
        self.wfile.flush()


def _model(alias, provider_port, key):
    return {
        "model_name": alias,
        "litellm_params": {
            "model": "custom_openai/" + alias,
            "api_base": f"http://127.0.0.1:{provider_port}/v1",
            "api_key": "os.environ/" + key,
            "max_parallel_requests": 1,
        },
        "model_info": {"supported_endpoints": ["/v1/chat/completions"]},
    }


def _availability(model):
    return {
        "digest": model_digest(model),
        "protocols": ["openai"],
        "native_pdf": False,
        "unavailable_reason": None,
    }


def _port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _wait(predicate, *, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise TimeoutError("local hot-load fixture did not become ready")


@pytest.fixture
def workers(tmp_path):
    from lifeworld.model_service.registry import bind_registry, initialize_registry
    from lifeworld.model_service.supervisor import ready

    Provider.requests = []
    Provider.credentials = []
    Provider.held = threading.Event()
    Provider.release = threading.Event()
    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()
    state = tmp_path / "state"
    registry = tmp_path / "registry"
    credentials = tmp_path / "models.env"
    credentials.write_text("OLD_HOTLOAD_KEY=old-local-fixture\n")
    credentials.chmod(0o600)
    old = _model("old-local", provider.server_port, "OLD_HOTLOAD_KEY")
    new = _model("new-local", provider.server_port, "NEW_HOTLOAD_KEY")
    new["model_info"]["max_request_bytes"] = 4096
    prepare_service(state, [old], default_model="old-local", litellm_revision="fixture")
    initialize_registry(registry, [old], {"old-local": _availability(old)})
    bind_registry(state, registry)
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""),
        "LIFEWORLD_MODEL_GATEWAY_STATE": str(state),
        "LIFEWORLD_MODEL_REGISTRY_ROOT": str(registry),
        "LIFEWORLD_MODEL_CREDENTIAL_ENV": str(credentials),
        "LIFEWORLD_MODEL_OWNER_PID": str(os.getpid()),
        "OLD_HOTLOAD_KEY": "old-local-fixture",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    }
    env.pop("NEW_HOTLOAD_KEY", None)
    children = []
    logs = []

    def start(module, *arguments):
        log = (tmp_path / f"child-{len(children)}.log").open("w")
        logs.append(log)
        child = subprocess.Popen(
            [sys.executable, "-m", module, *arguments],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        children.append(child)
        return child

    try:
        start("lifeworld.model_service.admission")
        _wait(lambda: ready(state / "admission.sock"))
        urls = []
        for _ in range(2):
            port = _port()
            start(
                "lifeworld.model_service.server",
                "--config",
                str(state / "litellm.yaml"),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            )
            urls.append(f"http://127.0.0.1:{port}")

        def healthy():
            assert all(child.poll() is None for child in children), str(tmp_path)
            try:
                return all(
                    httpx.get(
                        url + "/health/liveliness", timeout=1, trust_env=False
                    ).status_code
                    == 200
                    for url in urls
                )
            except httpx.HTTPError:
                return False

        _wait(healthy)
        yield {
            "state": state,
            "registry": registry,
            "credentials": credentials,
            "old": old,
            "new": new,
            "urls": urls,
            "children": children,
        }
    finally:
        Provider.release.set()
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in reversed(children):
            try:
                child.wait(timeout=40)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        for log in logs:
            log.close()
        provider.shutdown()
        provider.server_close()
        thread.join()


def _request(fixture, worker, alias, prompt, *, stream=False):
    token = register_identity(
        fixture["state"], trial="hotload-http-fixture", principal="agent", model=alias
    )
    return httpx.post(
        fixture["urls"][worker] + "/v1/chat/completions",
        headers={"Authorization": "Bearer " + token},
        json={
            "model": alias,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 32,
            "stream": stream,
        },
        timeout=60,
        trust_env=False,
    )


def test_two_workers_add_alias_without_losing_stream_or_shared_lease(workers):
    from lifeworld.model_service.registry import append_registry, read_registry

    fixture = workers
    before = read_registry(fixture["registry"])
    pids = [child.pid for child in fixture["children"]]
    with ThreadPoolExecutor(max_workers=2) as pool:
        held = pool.submit(
            _request, fixture, 0, "old-local", "held-old-request", stream=True
        )
        assert Provider.held.wait(15)
        queued = pool.submit(_request, fixture, 1, "old-local", "queued-old-request")
        time.sleep(0.3)
        assert not queued.done()
        fixture["credentials"].write_text(
            "OLD_HOTLOAD_KEY=old-local-fixture\nNEW_HOTLOAD_KEY=new-local-fixture\n"
        )
        added = append_registry(
            fixture["registry"],
            fixture["new"],
            _availability(fixture["new"]),
            expected_revision=before["revision"],
        )
        assert added["revision"] > before["revision"]
        try:
            for worker in range(2):
                response = _request(
                    fixture, worker, "new-local", f"new-worker-{worker}"
                )
                assert response.status_code == 200, response.text
                assert (
                    response.json()["choices"][0]["message"]["content"]
                    == f"OK:new-worker-{worker}"
                )
            assert not queued.done(), (
                "old capacity lease was released during hot loading"
            )
            assert not held.done(), "old stream was interrupted during hot loading"
            assert len([r for r in Provider.requests if r["model"] == "old-local"]) == 1
            assert [
                key for model, key in Provider.credentials if model == "new-local"
            ] == ["Bearer new-local-fixture", "Bearer new-local-fixture"]
            assert [child.pid for child in fixture["children"]] == pids
            assert all(child.poll() is None for child in fixture["children"])
        finally:
            Provider.release.set()
        assert held.result(timeout=10).status_code == 200
        assert queued.result(timeout=10).status_code == 200

    for worker in range(2):
        request_count = len(Provider.requests)
        response = _request(fixture, worker, "new-local", "x" * 8192)
        assert response.status_code == 413, response.text
        assert len(Provider.requests) == request_count

    current_bytes = (fixture["registry"] / "current.json").read_bytes()
    changed = deepcopy(fixture["old"])
    changed["litellm_params"]["model"] = "custom_openai/replaced"
    with pytest.raises(ValueError):
        append_registry(fixture["registry"], changed, _availability(changed))
    assert (fixture["registry"] / "current.json").read_bytes() == current_bytes
    for worker in range(2):
        response = _request(fixture, worker, "old-local", "after-rejected-change")
        assert response.status_code == 200, response.text


def test_invalid_registry_is_rejected_without_worker_restart(workers):
    fixture = workers
    pids = [child.pid for child in fixture["children"]]
    current = fixture["registry"] / "current.json"
    original = current.read_bytes()
    count = len(Provider.requests)
    try:
        current.write_text("{broken registry")
        for worker in range(2):
            response = _request(fixture, worker, "old-local", "invalid-registry")
            assert response.status_code >= 400
        assert len(Provider.requests) == count
        assert all(child.poll() is None for child in fixture["children"])
        assert [child.pid for child in fixture["children"]] == pids
    finally:
        current.write_bytes(original)
    for worker in range(2):
        response = _request(fixture, worker, "old-local", "registry-restored")
        assert response.status_code == 200, response.text
